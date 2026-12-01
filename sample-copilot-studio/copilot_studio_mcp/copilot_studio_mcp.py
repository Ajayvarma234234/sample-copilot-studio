"""Microsoft Copilot Studio MCP connector (FastMCP, Streamable HTTP, per-request credentials).

Two jobs in one connector:

CHAT with a published Copilot Studio agent (Bot Framework Direct Line), using ONE of these headers:
    X-CopilotStudio-Secret           the agent's web channel / Direct Line secret (recommended), or
    X-CopilotStudio-Token-Endpoint   the agent's token endpoint URL (agents without channel security)
    X-DirectLine-Region              optional: global (default), europe, india
  Conversations are stateless on this server: each answer returns conversation_id and watermark; pass them back to
  continue the same conversation. (In token-endpoint mode a conversation_token is returned too; pass it back.)

MANAGE agents in a Power Platform environment (Dataverse Web API), using:
    X-Dataverse-Url                  the environment URL, e.g. https://contoso.crm.dynamics.com
    and X-Dataverse-Token            an access token for that environment, or
    X-Azure-Tenant-Id + X-Azure-Client-Id + X-Azure-Client-Secret   an app registration that has an
                                     application user with a security role in that environment
  Lists agents, topics and conversation transcripts. publish_agent is OFF unless the operator sets
  COPILOT_ALLOW_PUBLISH=true (it uses Dataverse's PvaPublish action, which Microsoft marks "for internal use only").

Nothing is cached between calls; every call uses a fresh HTTP client, so callers never share credentials.
Secrets never appear in error messages.

Operator settings (environment variables, read on every call)
    DATAVERSE_ALLOWED_HOSTS         default '*.dynamics.com'
    TOKEN_ENDPOINT_ALLOWED_HOSTS    default '*.api.powerplatform.com'
    DIRECTLINE_BASE                 override the Direct Line address (normally chosen by X-DirectLine-Region)
    MS_LOGIN_BASE                   default https://login.microsoftonline.com
    COPILOT_ALLOW_PUBLISH           'true' enables publish_agent
    COPILOT_ALLOW_HTTP, COPILOT_ALLOW_PRIVATE   'true' for local testing only
    Link-local / cloud-metadata addresses are always refused.
"""
import asyncio
import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import socket
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, AsyncIterator
from urllib.parse import quote, urlsplit

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from pydantic import Field

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
DIRECTLINE_REGIONS = {
    "global": "https://directline.botframework.com/v3/directline",
    "europe": "https://europe.directline.botframework.com/v3/directline",
    "india": "https://india.directline.botframework.com/v3/directline",
}
GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
CONV_RE = re.compile(r"^[A-Za-z0-9_\-|.]{1,128}$")
WATERMARK_RE = re.compile(r"^[A-Za-z0-9_\-|.]{0,64}$")
AGENT_FIELDS = "botid,name,schemaname,publishedon,_publishedby_value,statecode,statuscode,language,authenticationmode,createdon,modifiedon"
STATUS = {1: "Provisioned", 2: "Deprovisioned", 3: "Provisioning", 4: "Provision failed", 5: "Missing license"}
AUTH_MODES = {0: "Unspecified", 1: "No authentication", 2: "Authenticate with Microsoft", 3: "Custom Entra ID", 4: "Generic OAuth2"}
FORMATTED = "@OData.Community.Display.V1.FormattedValue"

mcp = FastMCP(
    name="Copilot Studio MCP Server",
    instructions=(
        "Chat with a published Microsoft Copilot Studio agent (ask_agent, start_conversation) and manage agents in a "
        "Power Platform environment (list_agents, get_agent, list_topics, list_conversation_transcripts, "
        "get_conversation_transcript). To continue a chat, pass back the conversation_id and watermark from the "
        "previous answer. Use check_connection first to see which features the caller's headers enable."
    ),
)


def _flag(name: str) -> bool:
    return os.getenv(name, "").lower() == "true"


def _hosts(name: str, default: str) -> list[str]:
    return [p.strip().lower() for p in os.getenv(name, default).split(",") if p.strip()]


def _blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return True
    return (ip.is_private or ip.is_loopback) and not _flag("COPILOT_ALLOW_PRIVATE")


async def _safe_url(raw: str, allowed_env: str, allowed_default: str, what: str, allow_path: bool) -> tuple[str, str]:
    """Check a caller-supplied URL: https, an allowed host, no credentials, resolves to a public address."""
    raw = raw.strip()
    parts = urlsplit(raw)
    if parts.scheme != "https" and not (_flag("COPILOT_ALLOW_HTTP") and parts.scheme == "http"):
        raise ToolError(f"{what} must be an https:// address.")
    if not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ToolError(f"{what} is not a valid address.")
    if not allow_path and (parts.path not in ("", "/") or parts.query):
        raise ToolError(f"{what} must be just the environment address, e.g. https://contoso.crm.dynamics.com")
    host = parts.hostname.lower()
    patterns = _hosts(allowed_env, allowed_default)
    if not any(fnmatch.fnmatch(host, p) for p in patterns):
        raise ToolError(f"{what} host '{host}' is not allowed by this server (allowed: {', '.join(patterns)}).")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ToolError(f"Could not resolve '{host}'.") from exc
    for info in infos:
        if _blocked_ip(ipaddress.ip_address(info[4][0].split("%")[0])):
            raise ToolError(f"'{host}' points at a private or reserved address, which this server refuses.")
    if allow_path:
        return raw, host
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}", host


def _err_text(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return f"{err.get('code', '')}: {err.get('message', '')}".strip(": ")[:400]
        if isinstance(err, str):
            return f"{err}: {str(data.get('error_description', '')).splitlines()[0]}"[:400]
    except (ValueError, AttributeError, IndexError):
        pass
    return (resp.text or "").strip()[:300]


# =================================================================== CHAT (Direct Line)
class DirectLine:
    def __init__(self, client: httpx.AsyncClient, base: str, secret: str | None, token_endpoint: str | None):
        self.client, self.base, self.secret, self.token_endpoint = client, base, secret, token_endpoint

    async def _call(self, method: str, path: str, bearer: str, body: dict | None = None,
                    params: dict | None = None) -> Any:
        try:
            resp = await self.client.request(method, f"{self.base}{path}", json=body, params=params,
                                             headers={"Authorization": f"Bearer {bearer}"})
        except httpx.HTTPError as exc:
            raise ToolError(f"Could not reach Direct Line: {type(exc).__name__}.") from exc
        if resp.status_code in (401, 403):
            raise ToolError(f"Direct Line rejected the credentials (HTTP {resp.status_code}). Check the agent's "
                            "secret, or start a new conversation if the conversation token expired.")
        if resp.status_code == 404:
            raise ToolError("Direct Line: conversation not found (it may have expired). Start a new conversation.")
        if resp.status_code >= 400:
            raise ToolError(f"Direct Line returned HTTP {resp.status_code}: {_err_text(resp)}")
        return resp.json() if resp.content else None

    async def start(self) -> tuple[str, str | None]:
        """Start a conversation. Returns (conversation_id, conversation_token or None in secret mode)."""
        if self.secret:
            data = await self._call("POST", "/conversations", self.secret)
            return data["conversationId"], None
        try:
            resp = await self.client.get(self.token_endpoint)
        except httpx.HTTPError as exc:
            raise ToolError(f"Could not reach the agent's token endpoint: {type(exc).__name__}.") from exc
        if resp.status_code >= 400:
            raise ToolError(f"The agent's token endpoint returned HTTP {resp.status_code}: {_err_text(resp)}. If the "
                            "agent uses web channel security, send X-CopilotStudio-Secret instead.")
        data = resp.json()
        token = data.get("token")
        if not token:
            raise ToolError("The token endpoint did not return a Direct Line token.")
        conv = data.get("conversationId")
        if not conv:
            conv = (await self._call("POST", "/conversations", token))["conversationId"]
        return conv, token

    def bearer(self, conversation_token: str | None) -> str:
        if self.secret:
            return self.secret
        if not conversation_token:
            raise ToolError("To continue this conversation in token-endpoint mode, pass back conversation_token.")
        return conversation_token

    async def send(self, conv: str, bearer: str, activity: dict) -> str:
        data = await self._call("POST", f"/conversations/{quote(conv, safe='')}/activities", bearer, body=activity)
        return (data or {}).get("id", "")

    async def activities(self, conv: str, bearer: str, watermark: str | None) -> tuple[list[dict], str | None]:
        params = {"watermark": watermark} if watermark else None
        data = await self._call("GET", f"/conversations/{quote(conv, safe='')}/activities", bearer, params=params)
        return data.get("activities", []), data.get("watermark", watermark)


@asynccontextmanager
async def _directline() -> AsyncIterator[DirectLine]:
    h = get_http_headers(include_all=True)
    secret = (h.get("x-copilotstudio-secret") or "").strip()
    if secret.lower().startswith("bearer "):
        secret = secret[7:].strip()
    endpoint = (h.get("x-copilotstudio-token-endpoint") or "").strip()
    if not secret and not endpoint:
        raise ToolError("Chat needs the agent's 'X-CopilotStudio-Secret' header (web channel security secret) or its "
                        "'X-CopilotStudio-Token-Endpoint' header.")
    region = (h.get("x-directline-region") or "global").strip().lower()
    if region not in DIRECTLINE_REGIONS:
        raise ToolError(f"X-DirectLine-Region must be one of: {', '.join(DIRECTLINE_REGIONS)}.")
    base = os.getenv("DIRECTLINE_BASE", "").rstrip("/") or DIRECTLINE_REGIONS[region]
    if endpoint and not secret:
        endpoint, _ = await _safe_url(endpoint, "TOKEN_ENDPOINT_ALLOWED_HOSTS", "*.api.powerplatform.com",
                                      "X-CopilotStudio-Token-Endpoint", allow_path=True)
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
        yield DirectLine(client, base, secret or None, None if secret else endpoint)


def _card_text(node: Any, out: list[str]) -> None:
    """Pull readable text out of an Adaptive Card (TextBlock text, FactSet facts, action titles)."""
    if isinstance(node, dict):
        t = node.get("type")
        if t == "TextBlock" and node.get("text"):
            out.append(str(node["text"]))
        elif t == "FactSet":
            out.extend(f"{f.get('title', '')}: {f.get('value', '')}" for f in node.get("facts", []))
        elif t and t.startswith("Action.") and node.get("title"):
            out.append(f"[button] {node['title']}")
        for v in node.values():
            if isinstance(v, (dict, list)):
                _card_text(v, out)
    elif isinstance(node, list):
        for v in node:
            _card_text(v, out)


def _reply(a: dict) -> dict:
    out: dict[str, Any] = {"text": a.get("text") or ""}
    cards = []
    for att in a.get("attachments") or []:
        texts: list[str] = []
        _card_text(att.get("content"), texts)
        cards.append({"type": att.get("contentType", ""), "text": "\n".join(texts)})
    if cards:
        out["cards"] = cards
    actions = ((a.get("suggestedActions") or {}).get("actions")) or []
    if actions:
        out["suggested_replies"] = [x.get("title") or x.get("value") for x in actions]
    return out


def _user_id(conv: str, given: str | None) -> str:
    if given:
        if not re.fullmatch(r"[A-Za-z0-9_\-.@]{1,64}", given):
            raise ToolError("user_id may only contain letters, digits and _ - . @ (max 64).")
        return given
    return "mcp-user-" + hashlib.sha256(conv.encode()).hexdigest()[:12]


async def _collect(dl: DirectLine, conv: str, bearer: str, watermark: str | None, sent_id: str, user: str,
                   wait_seconds: int) -> tuple[list[dict], str | None, bool]:
    """Poll for the agent's replies. Stops ~2 s after the last reply (or on timeout / end of conversation)."""
    replies, ended = [], False
    deadline = time.monotonic() + wait_seconds
    last_reply_at, typing = None, False
    while time.monotonic() < deadline:
        acts, watermark = await dl.activities(conv, bearer, watermark)
        for a in acts:
            if (a.get("from") or {}).get("id") == user:
                continue
            kind = a.get("type")
            if kind == "message":
                replies.append(_reply(a))
                last_reply_at, typing = time.monotonic(), False
            elif kind == "typing":
                typing = True
            elif kind == "endOfConversation" or (kind == "event" and a.get("name") == "handoff.initiate"):
                ended = True
        if ended or (last_reply_at and not typing and time.monotonic() - last_reply_at >= 2.0):
            break
        await asyncio.sleep(0.6)
    return replies, watermark, ended


def _check_conv(conversation_id: str, watermark: str | None) -> None:
    if not CONV_RE.fullmatch(conversation_id):
        raise ToolError("conversation_id is not valid.")
    if watermark and not WATERMARK_RE.fullmatch(watermark):
        raise ToolError("watermark is not valid.")


@mcp.tool
async def ask_agent(
    message: Annotated[str, Field(min_length=1, max_length=4000, description="What to say to the agent.")],
    conversation_id: Annotated[str | None, Field(description="To continue a conversation: the conversation_id "
                                                 "from the previous answer. Leave empty to start a new one.")] = None,
    watermark: Annotated[str | None, Field(description="The watermark from the previous answer.")] = None,
    conversation_token: Annotated[str | None, Field(description="Token-endpoint mode only: conversation_token "
                                                    "from the previous answer.")] = None,
    wait_seconds: Annotated[int, Field(ge=3, le=120, description="Longest time to wait for the agent's reply.")] = 45,
    user_id: Annotated[str | None, Field(description="Optional stable id for the person chatting.")] = None,
    locale: Annotated[str | None, Field(description="Optional language, e.g. 'en-US'.")] = None,
) -> dict:
    """Send a message to the Copilot Studio agent and return its replies (text, card text, suggested replies).
    Returns conversation_id and watermark: pass them back to continue the same conversation."""
    async with _directline() as dl:
        token = None
        if conversation_id:
            _check_conv(conversation_id, watermark)
            conv, token = conversation_id, conversation_token
            bearer = dl.bearer(token)
        else:
            conv, token = await dl.start()
            bearer = dl.bearer(token)
            watermark = None
        user = _user_id(conv, user_id)
        activity = {"type": "message", "from": {"id": user}, "text": message}
        if locale:
            activity["locale"] = locale
        if not conversation_id:
            # skip anything already queued in a brand-new conversation (e.g. an automatic greeting)
            _, watermark = await dl.activities(conv, bearer, None)
        sent = await dl.send(conv, bearer, activity)
        replies, watermark, ended = await _collect(dl, conv, bearer, watermark, sent, user, wait_seconds)
        out = {"conversation_id": conv, "watermark": watermark, "replies": replies, "conversation_ended": ended}
        if not replies and not ended:
            out["note"] = (f"No reply within {wait_seconds} s. The agent may still be working: call "
                           "get_conversation_messages with this conversation_id and watermark.")
        if token:
            out["conversation_token"] = token
        return out


@mcp.tool
async def start_conversation(
    wait_seconds: Annotated[int, Field(ge=3, le=60)] = 20,
    user_id: Annotated[str | None, Field(description="Optional stable id for the person chatting.")] = None,
    locale: Annotated[str | None, Field(description="Optional language, e.g. 'en-US'.")] = None,
) -> dict:
    """Start a new conversation and return the agent's greeting (its Conversation Start topic)."""
    async with _directline() as dl:
        conv, token = await dl.start()
        bearer = dl.bearer(token)
        user = _user_id(conv, user_id)
        event = {"type": "event", "name": "startConversation", "from": {"id": user}}
        if locale:
            event["locale"] = locale
        sent = await dl.send(conv, bearer, event)
        replies, watermark, ended = await _collect(dl, conv, bearer, None, sent, user, wait_seconds)
        out = {"conversation_id": conv, "watermark": watermark, "greeting": replies, "conversation_ended": ended}
        if token:
            out["conversation_token"] = token
        return out


@mcp.tool
async def get_conversation_messages(
    conversation_id: Annotated[str, Field(description="conversation_id from a previous answer.")],
    watermark: Annotated[str | None, Field(description="Only messages after this watermark. Empty = all.")] = None,
    conversation_token: Annotated[str | None, Field(description="Token-endpoint mode only.")] = None,
    user_id: Annotated[str | None, Field(description="The same user_id used in the conversation, if any.")] = None,
) -> dict:
    """Read the messages in a conversation (all of them, or only those after a watermark), e.g. to pick up a reply
    that arrived after ask_agent stopped waiting."""
    _check_conv(conversation_id, watermark)
    user = _user_id(conversation_id, user_id)
    async with _directline() as dl:
        acts, new_wm = await dl.activities(conversation_id, dl.bearer(conversation_token), watermark)
        msgs = [{"from": "user" if (a.get("from") or {}).get("id") == user else "agent", **_reply(a)}
                for a in acts if a.get("type") == "message"]
        return {"conversation_id": conversation_id, "watermark": new_wm, "messages": msgs}


@mcp.tool
async def end_conversation(
    conversation_id: Annotated[str, Field(description="conversation_id from a previous answer.")],
    conversation_token: Annotated[str | None, Field(description="Token-endpoint mode only.")] = None,
    user_id: Annotated[str | None, Field(description="The same user_id used in the conversation, if any.")] = None,
) -> dict:
    """Tell the agent the conversation is over (sends endOfConversation)."""
    _check_conv(conversation_id, None)
    async with _directline() as dl:
        await dl.send(conversation_id, dl.bearer(conversation_token),
                      {"type": "endOfConversation", "from": {"id": _user_id(conversation_id, user_id)}})
        return {"conversation_id": conversation_id, "ended": True}


# =================================================================== MANAGE (Dataverse)
class Dataverse:
    def __init__(self, client: httpx.AsyncClient, base: str, token: str):
        self.client, self.base, self.token = client, base, token

    async def request(self, method: str, path: str, params: dict | None = None, body: Any = None,
                      page_size: int | None = None) -> Any:
        prefer = f'odata.include-annotations="{FORMATTED[1:]}"'
        if page_size:
            prefer += f",odata.maxpagesize={page_size}"
        url = path if path.startswith(self.base + "/api/data/v9.2/") else f"{self.base}/api/data/v9.2{path}"
        if not url.startswith(self.base + "/api/data/v9.2/"):
            raise ToolError("Refusing to follow a link outside the Dataverse environment.")
        try:
            resp = await self.client.request(method, url, params=params, json=body, headers={
                "Authorization": f"Bearer {self.token}", "Accept": "application/json", "OData-MaxVersion": "4.0",
                "OData-Version": "4.0", "Prefer": prefer})
        except httpx.HTTPError as exc:
            raise ToolError(f"Could not reach Dataverse: {type(exc).__name__}.") from exc
        if resp.status_code == 401:
            raise ToolError("Dataverse rejected the credentials (HTTP 401). The token may be expired or for another "
                            "environment, or the app registration has no application user in this environment.")
        if resp.status_code == 403:
            raise ToolError(f"Dataverse refused (HTTP 403): {_err_text(resp)}. The user or application user needs a "
                            "security role that can read Copilot Studio agents (e.g. Bot Author / System Customizer).")
        if resp.status_code == 404:
            raise ToolError(f"Not found in Dataverse (HTTP 404): {_err_text(resp)}")
        if resp.status_code >= 400:
            raise ToolError(f"Dataverse returned HTTP {resp.status_code}: {_err_text(resp)}")
        return resp.json() if resp.content else None

    async def list(self, path: str, params: dict, limit: int) -> list[dict]:
        rows: list[dict] = []
        data = await self.request("GET", path, params, page_size=min(limit, 500))
        while True:
            rows.extend(data.get("value", []))
            nxt = data.get("@odata.nextLink")
            if len(rows) >= limit or not nxt:
                break
            data = await self.request("GET", nxt, None, page_size=min(limit, 500))
        return rows[:limit]


async def _dataverse_token(client: httpx.AsyncClient, base: str, h: dict) -> str:
    token = (h.get("x-dataverse-token") or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if token:
        return token
    tenant = (h.get("x-azure-tenant-id") or "").strip()
    client_id = (h.get("x-azure-client-id") or "").strip()
    secret = h.get("x-azure-client-secret") or ""
    if not (tenant and client_id and secret):
        raise ToolError("Managing agents needs 'X-Dataverse-Token', or all three of 'X-Azure-Tenant-Id', "
                        "'X-Azure-Client-Id' and 'X-Azure-Client-Secret'.")
    if not TENANT_RE.fullmatch(tenant):
        raise ToolError("X-Azure-Tenant-Id must be a tenant GUID or a domain like contoso.onmicrosoft.com.")
    if not GUID_RE.fullmatch(client_id):
        raise ToolError("X-Azure-Client-Id must be the app's Application (client) ID, a GUID.")
    login = os.getenv("MS_LOGIN_BASE", "https://login.microsoftonline.com").rstrip("/")
    try:
        resp = await client.post(f"{login}/{tenant}/oauth2/v2.0/token", data={
            "grant_type": "client_credentials", "client_id": client_id, "client_secret": secret,
            "scope": f"{base}/.default"})
    except httpx.HTTPError as exc:
        raise ToolError(f"Could not reach the Microsoft sign-in service: {type(exc).__name__}.") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or "access_token" not in data:
        desc = str(data.get("error_description") or data.get("error") or f"HTTP {resp.status_code}").splitlines()[0]
        raise ToolError(f"Microsoft sign-in failed for the app registration: {desc[:300].replace(secret, '***')}")
    return data["access_token"]


@asynccontextmanager
async def _dataverse() -> AsyncIterator[Dataverse]:
    h = get_http_headers(include_all=True)
    raw = (h.get("x-dataverse-url") or "").strip()
    if not raw:
        raise ToolError("Managing agents needs the 'X-Dataverse-Url' header (e.g. https://contoso.crm.dynamics.com).")
    base, _ = await _safe_url(raw, "DATAVERSE_ALLOWED_HOSTS", "*.dynamics.com", "X-Dataverse-Url", allow_path=False)
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
        yield Dataverse(client, base, await _dataverse_token(client, base, h))


def _odata(v: str) -> str:
    return v.replace("'", "''")


def _agent_view(b: dict) -> dict:
    status = b.get("statuscode")
    return {
        "agent_id": b.get("botid"), "name": b.get("name"), "schema_name": b.get("schemaname"),
        "status": b.get(f"statuscode{FORMATTED}") or STATUS.get(status, status),
        "active": b.get("statecode") == 0,
        "published": bool(b.get("publishedon")), "published_on": b.get("publishedon"),
        "published_by": b.get(f"_publishedby_value{FORMATTED}"),
        "language": b.get(f"language{FORMATTED}") or b.get("language"),
        "authentication": b.get(f"authenticationmode{FORMATTED}") or AUTH_MODES.get(b.get("authenticationmode")),
        "created_on": b.get("createdon"), "modified_on": b.get("modifiedon"),
    }


async def _find_agent(dv: Dataverse, agent: str) -> dict:
    agent = agent.strip()
    if not agent or len(agent) > 200:
        raise ToolError("Give the agent's name, schema name or id.")
    if GUID_RE.fullmatch(agent):
        return await dv.request("GET", f"/bots({agent})", {"$select": AGENT_FIELDS})
    rows = await dv.list("/bots", {"$select": AGENT_FIELDS,
                                   "$filter": f"name eq '{_odata(agent)}' or schemaname eq '{_odata(agent)}'"}, 3)
    if not rows:
        raise ToolError(f"No agent named '{agent}' in this environment. Try list_agents.")
    if len(rows) > 1:
        raise ToolError(f"{len(rows)} agents are named '{agent}'; use the agent_id from list_agents.")
    return rows[0]


@mcp.tool
async def check_connection() -> dict:
    """Show which features the caller's headers enable and test them: chat (Direct Line) and manage (Dataverse)."""
    h = get_http_headers(include_all=True)
    out: dict[str, Any] = {}
    if h.get("x-copilotstudio-secret") or h.get("x-copilotstudio-token-endpoint"):
        try:
            async with _directline() as dl:
                conv, _ = await dl.start()
            out["chat"] = {"ok": True, "mode": "secret" if dl.secret else "token endpoint"}
        except ToolError as exc:
            out["chat"] = {"ok": False, "error": str(exc)}
    else:
        out["chat"] = {"ok": False, "error": "No X-CopilotStudio-Secret or X-CopilotStudio-Token-Endpoint header."}
    if h.get("x-dataverse-url"):
        try:
            async with _dataverse() as dv:
                who = await dv.request("GET", "/WhoAmI")
            out["manage"] = {"ok": True, "environment": dv.base, "user_id": who.get("UserId"),
                             "organization_id": who.get("OrganizationId")}
        except ToolError as exc:
            out["manage"] = {"ok": False, "error": str(exc)}
    else:
        out["manage"] = {"ok": False, "error": "No X-Dataverse-Url header."}
    out["publish_enabled"] = _flag("COPILOT_ALLOW_PUBLISH")
    return out


@mcp.tool
async def list_agents(
    name_contains: Annotated[str | None, Field(description="Only agents whose name contains this text.")] = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 50,
) -> dict:
    """List the Copilot Studio agents in the environment, most recently changed first, with publish status."""
    params = {"$select": AGENT_FIELDS, "$orderby": "modifiedon desc"}
    if name_contains and name_contains.strip():
        params["$filter"] = f"contains(name,'{_odata(name_contains.strip())}')"
    async with _dataverse() as dv:
        rows = await dv.list("/bots", params, limit)
        return {"environment": dv.base, "returned": len(rows), "agents": [_agent_view(b) for b in rows]}


@mcp.tool
async def get_agent(
    agent: Annotated[str, Field(description="Agent name, schema name or agent_id.")],
) -> dict:
    """Get one agent's details: status, publish date and publisher, language, authentication, and topic count."""
    async with _dataverse() as dv:
        b = await _find_agent(dv, agent)
        topics = await dv.list("/botcomponents", {
            "$select": "botcomponentid,statecode",
            "$filter": f"_parentbotid_value eq {b['botid']} and (componenttype eq 0 or componenttype eq 9)"}, 5000)
        return {"agent": _agent_view(b), "topics": len(topics),
                "topics_on": sum(1 for t in topics if t.get("statecode") == 0)}


@mcp.tool
async def list_topics(
    agent: Annotated[str, Field(description="Agent name, schema name or agent_id.")],
    limit: Annotated[int, Field(ge=1, le=1000)] = 200,
) -> dict:
    """List an agent's topics (name, description, on/off, last changed), sorted by name."""
    async with _dataverse() as dv:
        b = await _find_agent(dv, agent)
        rows = await dv.list("/botcomponents", {
            "$select": "botcomponentid,name,schemaname,description,componenttype,statecode,modifiedon",
            "$filter": f"_parentbotid_value eq {b['botid']} and (componenttype eq 0 or componenttype eq 9)",
            "$orderby": "name"}, limit)
        return {"agent": b.get("name"), "returned": len(rows), "topics": [
            {"topic_id": t.get("botcomponentid"), "name": t.get("name"), "schema_name": t.get("schemaname"),
             "description": t.get("description"), "on": t.get("statecode") == 0, "modified_on": t.get("modifiedon")}
            for t in rows]}


@mcp.tool
async def list_conversation_transcripts(
    agent: Annotated[str | None, Field(description="Only this agent (name, schema name or id). Empty = all agents.")] = None,
    days: Annotated[int, Field(ge=1, le=90, description="How many days back to look.")] = 7,
    limit: Annotated[int, Field(ge=1, le=500)] = 25,
) -> dict:
    """List recent conversation transcripts (newest first). Note: transcripts are not written for Teams-only or
    developer environments, and can take some time to appear after a conversation."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    async with _dataverse() as dv:
        flt = f"conversationstarttime ge {since}"
        name = None
        if agent:
            b = await _find_agent(dv, agent)
            flt += f" and _bot_conversationtranscriptid_value eq {b['botid']}"
            name = b.get("name")
        rows = await dv.list("/conversationtranscripts", {
            "$select": "conversationtranscriptid,name,conversationstarttime,_bot_conversationtranscriptid_value",
            "$filter": flt, "$orderby": "conversationstarttime desc"}, limit)
        return {"agent": name, "since": since, "returned": len(rows), "transcripts": [
            {"transcript_id": r.get("conversationtranscriptid"), "started": r.get("conversationstarttime"),
             "agent": r.get(f"_bot_conversationtranscriptid_value{FORMATTED}"), "conversation": r.get("name")}
            for r in rows]}


@mcp.tool
async def get_conversation_transcript(
    transcript_id: Annotated[str, Field(description="transcript_id from list_conversation_transcripts.")],
    max_messages: Annotated[int, Field(ge=1, le=1000)] = 200,
) -> dict:
    """Read one conversation transcript as a list of user / agent messages, plus the session outcome if recorded."""
    if not GUID_RE.fullmatch(transcript_id.strip()):
        raise ToolError("transcript_id must be the transcript's GUID from list_conversation_transcripts.")
    async with _dataverse() as dv:
        r = await dv.request("GET", f"/conversationtranscripts({transcript_id.strip()})", {
            "$select": "content,conversationstarttime,name,_bot_conversationtranscriptid_value"})
    try:
        content = json.loads(r.get("content") or "{}")
    except ValueError as exc:
        raise ToolError("The transcript content is not valid JSON.") from exc
    messages, outcome = [], None
    for a in content.get("activities", []):
        if a.get("type") == "message":
            role = (a.get("from") or {}).get("role")
            who = "user" if role in (1, "user") else "agent"
            stamp = a.get("timestamp")
            if isinstance(stamp, (int, float)):
                stamp = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
            messages.append({"from": who, "at": stamp, **_reply(a)})
        elif a.get("valueType") == "SessionInfo" and isinstance(a.get("value"), dict):
            outcome = a["value"].get("outcome")
    return {"transcript_id": transcript_id, "agent": r.get(f"_bot_conversationtranscriptid_value{FORMATTED}"),
            "started": r.get("conversationstarttime"), "outcome": outcome,
            "messages": messages[:max_messages], "truncated": len(messages) > max_messages}


@mcp.tool
async def publish_agent(
    agent: Annotated[str, Field(description="Agent name, schema name or agent_id.")],
) -> dict:
    """Publish an agent's latest changes. Disabled unless the server sets COPILOT_ALLOW_PUBLISH=true, because it uses
    Dataverse's PvaPublish action, which Microsoft documents as 'for internal use only'."""
    if not _flag("COPILOT_ALLOW_PUBLISH"):
        raise ToolError("Publishing is turned off on this server (the operator can enable it with "
                        "COPILOT_ALLOW_PUBLISH=true). Publish from Copilot Studio instead.")
    async with _dataverse() as dv:
        b = await _find_agent(dv, agent)
        result = await dv.request("POST", f"/bots({b['botid']})/Microsoft.Dynamics.CRM.PvaPublish", body={})
        after = await dv.request("GET", f"/bots({b['botid']})", {"$select": AGENT_FIELDS})
        return {"agent": b.get("name"), "publish_requested": True, "response": result,
                "published_on_before": b.get("publishedon"), "published_on_now": after.get("publishedon"),
                "note": "Publishing can take a few minutes; check published_on with get_agent."}


@mcp.custom_route("/health", methods=["GET"])
async def health(request):
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "ok", "server": "copilot-studio"})


if __name__ == "__main__":
    mcp.run(transport="http", host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")),
            stateless_http=True)
