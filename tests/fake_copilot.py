"""A fake Copilot Studio world for tests and the demo: Direct Line + agent token endpoint + Dataverse + sign-in.

Direct Line (/v3/directline): start conversations with an agent's secret or a token from its token endpoint,
post activities, read them with watermarks. Each fake agent answers in the background with realistic timing:
typing indicators, several messages, an Adaptive Card with facts and a button, suggested replies, a slow answer,
and endOfConversation. One agent greets automatically when a conversation starts; both greet on the
'startConversation' event. A secret only works for its own agent's conversations.

Dataverse (/api/data/v9.2): WhoAmI, bots, botcomponents (topics), conversationtranscripts, the PvaPublish action,
$select / $filter (eq, ge, contains, and/or, parentheses) / $orderby / paging via Prefer odata.maxpagesize, and
FormattedValue annotations. App tokens come from a fake sign-in endpoint and must be requested for the
environment URL; an app without a security role gets 403.
"""
import json
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

FV = "@OData.Community.Display.V1.FormattedValue"


def gid() -> str:
    return str(uuid.uuid4())


def now_iso(offset_minutes: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=offset_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Agent:
    def __init__(self, name: str, schema: str, secret: str | None, auto_greet: bool = False):
        self.name, self.schema, self.secret, self.auto_greet = name, schema, secret, auto_greet
        self.bot_id = "28:" + gid()


class World:
    def __init__(self):
        self.lock = threading.Lock()
        self.agents: dict[str, Agent] = {}
        self.convs: dict[str, dict] = {}           # id -> {"agent", "activities", "tokens"}
        self.requests: list[dict] = []
        self.base = ""
        # Dataverse
        self.tenant = gid()
        self.apps: dict[str, dict] = {}            # client_id -> {"secret", "role": bool}
        self.dv_tokens: dict[str, dict] = {}
        self.org_id, self.app_user = gid(), gid()
        self.bots: dict[str, dict] = {}
        self.components: list[dict] = []
        self.transcripts: dict[str, dict] = {}
        self.publishes: list[str] = []

    # ------------------------------------------------ direct line
    def new_conv(self, agent: Agent) -> dict:
        cid = secrets.token_hex(10) + "-in"
        conv = {"id": cid, "agent": agent, "activities": [], "tokens": set(), "user_msgs": 0}
        self.convs[cid] = conv
        if agent.auto_greet:
            self._bot(conv, {"type": "message", "text": f"Hello, I'm the {agent.name}."})
        return conv

    def _bot(self, conv: dict, act: dict):
        with self.lock:
            act = {**act, "from": {"id": conv["agent"].bot_id, "name": conv["agent"].name, "role": "bot"},
                   "id": f"{conv['id']}|{len(conv['activities']):07d}", "timestamp": now_iso()}
            conv["activities"].append(act)

    def _respond(self, conv: dict, act: dict):
        a, text = conv["agent"], (act.get("text") or "").lower()
        reply = lambda t, **kw: self._bot(conv, {"type": "message", "text": t, "replyToId": act["id"], **kw})
        typing = lambda: self._bot(conv, {"type": "typing"})
        if act.get("type") == "event" and act.get("name") == "startConversation":
            time.sleep(0.3)
            reply(f"Hi! I'm the {a.name}. How can I help?",
                  suggestedActions={"actions": [{"type": "imBack", "title": "Leave policy", "value": "leave policy"}]})
            return
        if act.get("type") != "message":
            return
        conv["user_msgs"] += 1
        if "leave" in text:
            typing()
            time.sleep(1.2)
            reply("Full-time employees get 24 days of paid leave per year.")
            time.sleep(0.8)
            card = {"type": "AdaptiveCard", "body": [
                {"type": "TextBlock", "text": "Leave policy summary", "weight": "Bolder"},
                {"type": "FactSet", "facts": [{"title": "Annual", "value": "24 days"}, {"title": "Sick", "value": "12 days"}]}],
                "actions": [{"type": "Action.OpenUrl", "title": "Open the full policy", "url": "https://example.com/leave"}]}
            reply("", attachments=[{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}],
                  suggestedActions={"actions": [{"type": "imBack", "title": "Apply for leave", "value": "apply"},
                                                {"type": "imBack", "title": "Talk to HR", "value": "hr"}]})
        elif "slow" in text:
            typing()
            time.sleep(4.5)
            reply("Done thinking: here is the slow answer.")
        elif "bye" in text:
            reply("Goodbye!")
            self._bot(conv, {"type": "endOfConversation", "code": "completedSuccessfully"})
        elif "who are you" in text:
            reply(f"I am the {a.name}.")
        else:
            time.sleep(0.2)
            reply(f"{a.name} got message #{conv['user_msgs']}: {act.get('text')}")

    def post(self, conv: dict, act: dict) -> str:
        with self.lock:
            act = {**act, "id": f"{conv['id']}|{len(conv['activities']):07d}", "timestamp": now_iso()}
            conv["activities"].append(act)
        threading.Thread(target=self._respond, args=(conv, act), daemon=True).start()
        return act["id"]

    # ------------------------------------------------ dataverse data
    def seed_dataverse(self):
        megan = gid()
        for name, schema, published, status in [("HR Helpdesk", "cr1a2_hrHelpdesk", now_iso(-600), 1),
                                                ("IT Helpdesk", "cr1a2_itHelpdesk", now_iso(-60), 1),
                                                ("Sales Coach", "cr1a2_salesCoach", None, 1),
                                                ("Old Bot", "cr1a2_oldBot", now_iso(-90000), 2),
                                                ("Twin", "cr1a2_twinA", None, 1), ("Twin", "cr1a2_twinB", None, 1)]:
            bid = gid()
            self.bots[bid] = {"botid": bid, "name": name, "schemaname": schema, "publishedon": published,
                              "_publishedby_value": megan if published else None, "statecode": 0 if status == 1 else 1,
                              "statuscode": status, "language": 1033, "authenticationmode": 2,
                              "createdon": now_iso(-100000), "modifiedon": now_iso(-len(self.bots) * 30)}
        hr = self.bot("HR Helpdesk")["botid"]
        it = self.bot("IT Helpdesk")["botid"]
        for parent, name, ctype, state in [(hr, "Greeting", 9, 0), (hr, "Leave policy", 9, 0), (hr, "Payroll", 9, 1),
                                           (hr, "Escalate", 9, 0), (hr, "User name", 2, 0), (hr, "Old classic topic", 0, 0),
                                           (it, "Reset password", 9, 0), (it, "VPN help", 9, 0)]:
            self.components.append({"botcomponentid": gid(), "_parentbotid_value": parent, "name": name,
                                    "schemaname": f"x.topic.{name.replace(' ', '')}", "description": f"{name} topic",
                                    "componenttype": ctype, "statecode": state, "modifiedon": now_iso(-5)})
        content = {"activities": [
            {"type": "event", "valueType": "ConversationInfo", "value": {"isDesignMode": False, "locale": "en-US"}},
            {"type": "message", "from": {"id": "u1", "role": 1}, "text": "How many leave days do I get?",
             "timestamp": 1764560000},
            {"type": "message", "from": {"id": "b1", "role": 0}, "text": "Full-time employees get 24 days.",
             "timestamp": 1764560003},
            {"type": "message", "from": {"id": "u1", "role": 1}, "text": "Thanks", "timestamp": 1764560010},
            {"type": "trace", "valueType": "SessionInfo", "value": {"outcome": "Resolved", "turnCount": 2}}]}
        for i, (bot, start) in enumerate([(hr, now_iso(-60)), (hr, now_iso(-60 * 24 * 3)), (it, now_iso(-120)),
                                          (hr, now_iso(-60 * 24 * 30))]):
            tid = gid()
            self.transcripts[tid] = {"conversationtranscriptid": tid, "name": f"conv-{i}_{bot}",
                                     "conversationstarttime": start, "_bot_conversationtranscriptid_value": bot,
                                     "content": json.dumps(content)}
        self.megan = megan

    def bot(self, name: str) -> dict:
        return next(b for b in self.bots.values() if b["name"] == name)

    def add_app(self, role: bool = True) -> tuple[str, str]:
        cid, secret = gid(), "dv~" + secrets.token_hex(8)
        self.apps[cid] = {"secret": secret, "role": role}
        return cid, secret


def demo_world() -> tuple[World, dict]:
    w = World()
    hr = Agent("HR Helpdesk", "cr1a2_hrHelpdesk", "hr-secret-" + secrets.token_hex(6))
    it = Agent("IT Helpdesk", "cr1a2_itHelpdesk", "it-secret-" + secrets.token_hex(6), auto_greet=True)
    open_agent = Agent("Public FAQ", "cr1a2_publicFaq", None)
    w.agents = {a.schema: a for a in (hr, it, open_agent)}
    w.seed_dataverse()
    info = {"hr": hr, "it": it, "open": open_agent, "app": w.add_app(True), "app_norole": w.add_app(False),
            "user_token": "dv-user-" + secrets.token_hex(8)}
    w.dv_tokens[info["user_token"]] = {"role": True, "user": w.megan}
    return w, info


# ------------------------------------------------------------------ filter parser for the fake Dataverse
TOK = re.compile(r"\s*(\(|\)|and\b|or\b|contains\((\w+),'((?:[^']|'')*)'\)|(\w+) (eq|ne|ge|le|gt|lt) "
                 r"('(?:[^']|'')*'|[\w:.\-]+))")


def _parse_filter(expr: str):
    toks, pos = [], 0
    while pos < len(expr):
        m = TOK.match(expr, pos)
        if not m:
            raise ValueError(f"cannot parse filter near: {expr[pos:pos + 30]}")
        toks.append(m)
        pos = m.end()
    i = 0

    def atom(m):
        if m.group(2):
            field, val = m.group(2), m.group(3).replace("''", "'").lower()
            return lambda r: val in str(r.get(field) or "").lower()
        field, op, raw = m.group(4), m.group(5), m.group(6)
        val: object = raw[1:-1].replace("''", "'") if raw.startswith("'") else (int(raw) if raw.isdigit() else raw)

        def f(r):
            have = r.get(field)
            if isinstance(val, int):
                have = int(have) if have is not None else None
            elif isinstance(val, str) and op == "eq":
                return str(have or "").lower() == val.lower()
            if have is None:
                return False
            return {"eq": have == val, "ne": have != val, "ge": have >= val, "le": have <= val,
                    "gt": have > val, "lt": have < val}[op]
        return f

    def expr_():
        nonlocal i
        left = term()
        while i < len(toks) and toks[i].group(1) == "or":
            i += 1
            right = term()
            left = (lambda a, b: lambda r: a(r) or b(r))(left, right)
        return left

    def term():
        nonlocal i
        left = factor()
        while i < len(toks) and toks[i].group(1) == "and":
            i += 1
            right = factor()
            left = (lambda a, b: lambda r: a(r) and b(r))(left, right)
        return left

    def factor():
        nonlocal i
        t = toks[i]
        i += 1
        if t.group(1) == "(":
            inner = expr_()
            i += 1  # ')'
            return inner
        return atom(t)
    return expr_()


def make_handler(w: World):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, payload=None):
            body = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def _log(self, kind: str, **extra):
            with w.lock:
                w.requests.append({"kind": kind, "method": self.command, "path": urlsplit(self.path).path, **extra})

        # ---------------- Direct Line
        def directline(self, method: str, path: str, params: dict):
            auth = self.headers.get("Authorization", "")[7:]
            agent = next((a for a in w.agents.values() if a.secret and a.secret == auth), None)
            self._log("directline", agent=agent.name if agent else None)
            if path == "/conversations" and method == "POST":
                if agent:
                    conv = w.new_conv(agent)
                else:
                    conv = next((c for c in w.convs.values() if auth in c["tokens"] and not c["activities"]), None)
                    if not conv:
                        return self._send(403, {"error": {"code": "BadArgument", "message": "Forbidden"}})
                tok = "conv-token-" + secrets.token_hex(8)
                conv["tokens"].add(tok)
                return self._send(201, {"conversationId": conv["id"], "token": tok, "expires_in": 3600})
            m = re.fullmatch(r"/conversations/([^/]+)/activities", path)
            if not m:
                return self._send(404, {"error": {"code": "NotFound", "message": "no route"}})
            conv = w.convs.get(unquote(m.group(1)))
            if not conv:
                return self._send(404, {"error": {"code": "BadArgument", "message": "Conversation not found"}})
            if not (agent is conv["agent"] or auth in conv["tokens"]):
                return self._send(403, {"error": {"code": "BadArgument", "message": "Forbidden"}})
            if method == "POST":
                act = json.loads(self._body() or b"{}")
                return self._send(200, {"id": w.post(conv, act)})
            wm = int(params.get("watermark") or 0)
            with w.lock:
                acts = conv["activities"][wm:]
                total = len(conv["activities"])
            return self._send(200, {"activities": acts, "watermark": str(total)})

        def token_endpoint(self, schema: str):
            agent = w.agents.get(schema)
            self._log("token_endpoint", agent=agent.name if agent else None)
            if not agent:
                return self._send(404, {"error": {"code": "BotNotFound", "message": "Bot not found"}})
            if agent.secret:
                return self._send(403, {"error": {"code": "Forbidden", "message": "Web channel security is enabled"}})
            conv = w.new_conv(agent)
            tok = "conv-token-" + secrets.token_hex(8)
            conv["tokens"].add(tok)
            return self._send(200, {"token": tok, "expires_in": 3600, "conversationId": conv["id"]})

        # ---------------- sign-in
        def login(self, tenant: str):
            form = {k: v[0] for k, v in parse_qs(self._body().decode()).items()}
            self._log("login", client=form.get("client_id"))
            if tenant != w.tenant:
                return self._send(400, {"error": "invalid_request",
                                        "error_description": f"AADSTS90002: Tenant '{tenant}' not found.\r\nTrace ID: t"})
            app = w.apps.get(form.get("client_id", ""))
            if not app:
                return self._send(400, {"error": "unauthorized_client", "error_description": "AADSTS700016: App not found."})
            if form.get("client_secret") != app["secret"]:
                return self._send(401, {"error": "invalid_client",
                                        "error_description": "AADSTS7000215: Invalid client secret provided.\r\nTrace ID: t"})
            if form.get("scope") != f"{w.base}/.default":
                return self._send(400, {"error": "invalid_scope", "error_description": "AADSTS70011: bad scope"})
            tok = "dv-app-" + secrets.token_hex(8)
            w.dv_tokens[tok] = {"role": app["role"], "user": w.app_user, "client": form["client_id"]}
            return self._send(200, {"access_token": tok, "token_type": "Bearer", "expires_in": 3599})

        # ---------------- Dataverse
        def dataverse(self, method: str, path: str, params: dict):
            ctx = w.dv_tokens.get(self.headers.get("Authorization", "")[7:])
            prefer = self.headers.get("Prefer", "")
            self._log("dataverse", params=params, prefer=prefer, client=(ctx or {}).get("client"))
            if not ctx:
                return self._send(401, None)
            if not ctx["role"]:
                return self._send(403, {"error": {"code": "0x80040220",
                                                  "message": "Principal user is missing prvReadbot privilege."}})
            annotate = "FormattedValue" in prefer
            m = re.search(r"odata\.maxpagesize=(\d+)", prefer)
            page = min(int(m.group(1)), 2) if m else 5000  # tiny pages so paging is exercised

            def fmt(rec: dict) -> dict:
                out = dict(rec)
                if annotate:
                    if "statuscode" in rec:
                        out["statuscode" + FV] = {1: "Provisioned", 2: "Deprovisioned"}.get(rec["statuscode"])
                    if "language" in rec:
                        out["language" + FV] = "English"
                    if rec.get("_publishedby_value"):
                        out["_publishedby_value" + FV] = "Megan Bowen"
                    if "_bot_conversationtranscriptid_value" in rec:
                        out["_bot_conversationtranscriptid_value" + FV] = w.bots[rec["_bot_conversationtranscriptid_value"]]["name"]
                return out

            def select(rec: dict) -> dict:
                sel = params.get("$select")
                return fmt({k: rec.get(k) for k in sel.split(",")} if sel else rec)

            def listing(rows: list[dict]):
                if "$skiptoken" in params:
                    rows = w.pages.pop(params["$skiptoken"], [])
                    first, rest = rows[:page], rows[page:]
                else:
                    try:
                        if "$filter" in params:
                            f = _parse_filter(params["$filter"])
                            rows = [r for r in rows if f(r)]
                    except (ValueError, IndexError) as exc:
                        return self._send(400, {"error": {"code": "0x80060888", "message": str(exc)}})
                    ob = params.get("$orderby")
                    if ob:
                        field, _, direction = ob.partition(" ")
                        rows = sorted(rows, key=lambda r: str(r.get(field) or ""), reverse=direction == "desc")
                    rows = [select(r) for r in rows]
                    first, rest = rows[:page], rows[page:]
                out = {"value": first}
                if rest:
                    tok = secrets.token_hex(5)
                    w.pages[tok] = rest
                    out["@odata.nextLink"] = f"{w.base}/api/data/v9.2{path}?$skiptoken={tok}"
                return self._send(200, out)

            if path == "/WhoAmI":
                return self._send(200, {"UserId": ctx["user"], "OrganizationId": w.org_id, "BusinessUnitId": gid()})
            if path == "/bots" and method == "GET":
                return listing(list(w.bots.values()))
            m = re.fullmatch(r"/bots\(([0-9a-f-]{36})\)(/Microsoft\.Dynamics\.CRM\.PvaPublish)?", path)
            if m:
                b = w.bots.get(m.group(1))
                if not b:
                    return self._send(404, {"error": {"code": "0x80040217", "message": "bot With Id = x Does Not Exist"}})
                if m.group(2) and method == "POST":
                    b["publishedon"] = now_iso()
                    b["_publishedby_value"] = ctx["user"]
                    w.publishes.append(b["botid"])
                    return self._send(200, {"@odata.context": "x", "PublishedBotContentId": gid()})
                return self._send(200, select(b))
            if path == "/botcomponents":
                return listing(w.components)
            if path == "/conversationtranscripts":
                return listing(list(w.transcripts.values()))
            m = re.fullmatch(r"/conversationtranscripts\(([0-9a-f-]{36})\)", path)
            if m:
                t = w.transcripts.get(m.group(1))
                return self._send(200, select(t)) if t else \
                    self._send(404, {"error": {"code": "0x80040217", "message": "transcript does not exist"}})
            return self._send(400, {"error": {"code": "0x0", "message": f"unsupported {method} {path}"}})

        def route(self, method: str):
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            params = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
            if path.startswith("/v3/directline"):
                return self.directline(method, path[len("/v3/directline"):], params)
            m = re.fullmatch(r"/powervirtualagents/botsbyschema/([^/]+)/directline/token", path)
            if m and method == "GET":
                return self.token_endpoint(m.group(1))
            m = re.fullmatch(r"/([^/]+)/oauth2/v2\.0/token", path)
            if m and method == "POST":
                return self.login(m.group(1))
            if path.startswith("/api/data/v9.2/"):
                return self.dataverse(method, path[len("/api/data/v9.2"):], params)
            return self._send(404, {"error": {"code": "NotFound", "message": path}})

        def do_GET(self):
            self.route("GET")

        def do_POST(self):
            self.route("POST")
    return H


def start(w: World) -> tuple[ThreadingHTTPServer, str]:
    """Serve on 127.0.0.1. The same base URL acts as Direct Line, token endpoints, Dataverse and sign-in."""
    w.pages = {}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(w))
    w.base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, w.base


def token_endpoint(w: World, agent: Agent) -> str:
    return f"{w.base}/powervirtualagents/botsbyschema/{agent.schema}/directline/token?api-version=2022-03-01-preview"


def test_env(base: str) -> dict:
    """Environment variables that point the connector at this fake (testing only)."""
    return {"DIRECTLINE_BASE": f"{base}/v3/directline", "MS_LOGIN_BASE": base, "DATAVERSE_ALLOWED_HOSTS": "127.0.0.1",
            "TOKEN_ENDPOINT_ALLOWED_HOSTS": "127.0.0.1", "COPILOT_ALLOW_HTTP": "true", "COPILOT_ALLOW_PRIVATE": "true"}
