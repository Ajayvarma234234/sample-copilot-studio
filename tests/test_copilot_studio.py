"""Copilot Studio connector: chat (Direct Line) and manage (Dataverse) tools against a fake Copilot Studio world,
over real HTTP with real headers.

Covers: secret and token-endpoint chat, multi-turn continuation with conversation_id + watermark, waiting for
multi-part answers (typing, delayed messages, Adaptive Cards, suggested replies), automatic greetings skipped,
slow answers picked up later, end of conversation, a secret never reaching another agent's conversation, two agents
at once without mix-ups; Dataverse sign-in (app registration and token), missing roles, agents / topics /
transcripts with paging and OData quoting, publish switched off by default; URL rules; and the portal JSON.

Run:  python tests/test_copilot_studio.py      (last line: copilot-studio: PASS)
"""
import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import traceback
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "copilot_studio_mcp"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_copilot  # noqa: E402

spec = importlib.util.spec_from_file_location("copilot_server", PKG / "copilot_studio_mcp.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

failures: list[str] = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_connector(extra_env: dict) -> tuple[subprocess.Popen, str]:
    port = free_port()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("COPILOT_", "DATAVERSE_", "TOKEN_ENDPOINT_", "DIRECTLINE_", "MS_"))}
    env.update({"PORT": str(port), "HOST": "127.0.0.1", **extra_env})
    proc = subprocess.Popen([sys.executable, "-m", "copilot_studio_mcp.copilot_studio_mcp"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2):
                return proc, f"http://127.0.0.1:{port}/mcp"
        except OSError:
            time.sleep(0.5)
    proc.terminate()
    raise RuntimeError("connector did not start")


@asynccontextmanager
async def connect(url: str, headers: dict):
    async with Client(StreamableHttpTransport(url, headers=headers), timeout=180) as c:
        yield c


async def call(c, tool, args=None):
    return json.loads((await c.call_tool(tool, args or {})).content[0].text)


async def expect_error(c, tool, args, needle, label):
    try:
        await c.call_tool(tool, args or {})
        check(False, f"{label}: expected an error, call succeeded")
    except Exception as exc:
        check(needle.lower() in str(exc).lower(), f"{label}: wrong error: {str(exc)[:250]}")
        return str(exc)
    return ""


def texts(replies: list[dict]) -> list[str]:
    return [r["text"] for r in replies]


def unit_tests():
    for k in ("COPILOT_ALLOW_HTTP", "COPILOT_ALLOW_PRIVATE", "DATAVERSE_ALLOWED_HOSTS", "TOKEN_ENDPOINT_ALLOWED_HOSTS"):
        os.environ.pop(k, None)

    async def go():
        for raw, needle in [("http://contoso.crm.dynamics.com", "https"), ("https://evil.example.com", "not allowed"),
                            ("https://contoso.crm.dynamics.com.evil.com", "not allowed"),
                            ("https://contoso.crm.dynamics.com/api/data", "just the environment"),
                            ("https://u:p@contoso.crm.dynamics.com", "not a valid")]:
            try:
                await mod._safe_url(raw, "DATAVERSE_ALLOWED_HOSTS", "*.dynamics.com", "X-Dataverse-Url", False)
                check(False, f"{raw} should be refused")
            except Exception as exc:
                check(needle in str(exc), f"{raw}: wrong error {exc}")
        try:
            await mod._safe_url("https://evil.example.com/token", "TOKEN_ENDPOINT_ALLOWED_HOSTS",
                                "*.api.powerplatform.com", "X-CopilotStudio-Token-Endpoint", True)
            check(False, "token endpoint on another host should be refused")
        except Exception as exc:
            check("not allowed" in str(exc), f"token endpoint host: {exc}")
    asyncio.run(go())
    import ipaddress
    check(mod._blocked_ip(ipaddress.ip_address("169.254.169.254")), "metadata IP blocked")
    out: list[str] = []
    mod._card_text({"type": "AdaptiveCard", "body": [{"type": "TextBlock", "text": "Hi"},
                                                     {"type": "FactSet", "facts": [{"title": "A", "value": "1"}]}],
                    "actions": [{"type": "Action.Submit", "title": "Go"}]}, out)
    check(out == ["Hi", "A: 1", "[button] Go"], f"card text: {out}")


async def chat_tests(url: str, w, info):
    hr = {"X-CopilotStudio-Secret": info["hr"].secret}
    it = {"X-CopilotStudio-Secret": info["it"].secret}

    async with connect(url, {}) as c:
        r = await call(c, "check_connection")
        check(not r["chat"]["ok"] and not r["manage"]["ok"] and r["publish_enabled"] is False, f"no headers: {r}")
        await expect_error(c, "ask_agent", {"message": "hi"}, "X-CopilotStudio-Secret", "chat without headers")
    async with connect(url, {**hr, "X-DirectLine-Region": "mars"}) as c:
        await expect_error(c, "ask_agent", {"message": "hi"}, "X-DirectLine-Region", "bad region")
    async with connect(url, {"X-CopilotStudio-Secret": "wrong-secret-123"}) as c:
        err = await expect_error(c, "ask_agent", {"message": "hi"}, "rejected the credentials", "wrong secret")
        check("wrong-secret-123" not in err, "secret leaked into error")

    async with connect(url, hr) as c:
        r = await call(c, "ask_agent", {"message": "What is the leave policy?"})
        rep = r["replies"]
        check(len(rep) == 2 and "24 days of paid leave" in rep[0]["text"], f"leave answer: {rep}")
        card = rep[1]["cards"][0]["text"] if len(rep) > 1 and rep[1].get("cards") else ""
        check("Annual: 24 days" in card and "[button] Open the full policy" in card, f"card text: {card!r}")
        check(len(rep) > 1 and rep[1].get("suggested_replies") == ["Apply for leave", "Talk to HR"], "suggested replies")
        check(r["conversation_id"] and r["watermark"] and "conversation_token" not in r, f"conversation info: {r}")
        r2 = await call(c, "ask_agent", {"message": "hello again", "conversation_id": r["conversation_id"],
                                         "watermark": r["watermark"]})
        check(texts(r2["replies"]) == ["HR Helpdesk got message #2: hello again"], f"continued conversation: {r2}")

        g = await call(c, "start_conversation")
        check(texts(g["greeting"]) == ["Hi! I'm the HR Helpdesk. How can I help?"] and
              g["greeting"][0]["suggested_replies"] == ["Leave policy"], f"greeting: {g}")

        s = await call(c, "ask_agent", {"message": "slow question", "wait_seconds": 3})
        check(s["replies"] == [] and "get_conversation_messages" in s.get("note", ""), f"slow: {s}")
        await asyncio.sleep(3.5)
        m = await call(c, "get_conversation_messages", {"conversation_id": s["conversation_id"],
                                                        "watermark": s["watermark"]})
        check([x["text"] for x in m["messages"]] == ["Done thinking: here is the slow answer."] and
              m["messages"][0]["from"] == "agent", f"late reply: {m}")
        allm = await call(c, "get_conversation_messages", {"conversation_id": s["conversation_id"]})
        check([x["from"] for x in allm["messages"]] == ["user", "agent"], f"history roles: {allm['messages']}")

        b = await call(c, "ask_agent", {"message": "bye"})
        check(b["conversation_ended"] and texts(b["replies"]) == ["Goodbye!"], f"end of conversation: {b}")
        e = await call(c, "end_conversation", {"conversation_id": r["conversation_id"]})
        conv = w.convs[r["conversation_id"]]
        check(e["ended"] and conv["activities"][-1]["type"] == "endOfConversation", "end_conversation sent")
        await expect_error(c, "ask_agent", {"message": "x", "conversation_id": "../../etc"}, "not valid", "bad conv id")

    async with connect(url, it) as c:
        r = await call(c, "ask_agent", {"message": "who are you"})
        check(texts(r["replies"]) == ["I am the IT Helpdesk."], f"automatic greeting must be skipped: {r['replies']}")
        hr_conv = next(cid for cid, cv in w.convs.items() if cv["agent"] is info["hr"])
        await expect_error(c, "ask_agent", {"message": "peek", "conversation_id": hr_conv}, "rejected",
                           "IT secret on an HR conversation")

    # token endpoint mode (agent without web channel security)
    te = {"X-CopilotStudio-Token-Endpoint": fake_copilot.token_endpoint(w, info["open"])}
    async with connect(url, te) as c:
        r = await call(c, "ask_agent", {"message": "first"})
        check(texts(r["replies"]) == ["Public FAQ got message #1: first"] and r.get("conversation_token"),
              f"token endpoint chat: {r}")
        await expect_error(c, "ask_agent", {"message": "second", "conversation_id": r["conversation_id"],
                                            "watermark": r["watermark"]}, "conversation_token", "missing token")
        r2 = await call(c, "ask_agent", {"message": "second", "conversation_id": r["conversation_id"],
                                         "watermark": r["watermark"], "conversation_token": r["conversation_token"]})
        check(texts(r2["replies"]) == ["Public FAQ got message #2: second"], f"token mode continue: {r2}")
    async with connect(url, {"X-CopilotStudio-Token-Endpoint": fake_copilot.token_endpoint(w, info["hr"])}) as c:
        await expect_error(c, "ask_agent", {"message": "hi"}, "X-CopilotStudio-Secret", "secured agent via endpoint")

    # two agents at the same time
    async def who(h):
        async with connect(url, h) as c:
            return texts((await call(c, "ask_agent", {"message": "who are you"}))["replies"])[-1]
    names = await asyncio.gather(*[who(hr if i % 2 == 0 else it) for i in range(10)])
    check(names == ["I am the HR Helpdesk.", "I am the IT Helpdesk."] * 5, f"isolation: {names}")


async def manage_tests(url: str, url_publish: str, w, info):
    cid, secret = info["app"]
    dv = {"X-Dataverse-Url": w.base, "X-Azure-Tenant-Id": w.tenant, "X-Azure-Client-Id": cid,
          "X-Azure-Client-Secret": secret}

    async with connect(url, {"X-Dataverse-Url": w.base}) as c:
        await expect_error(c, "list_agents", {}, "X-Dataverse-Token", "no credentials")
    async with connect(url, {**dv, "X-Dataverse-Url": w.base + "/api/data/v9.2"}) as c:
        await expect_error(c, "list_agents", {}, "just the environment", "url with path")
    async with connect(url, {**dv, "X-Azure-Client-Secret": "Bad~Secret~9"}) as c:
        err = await expect_error(c, "list_agents", {}, "AADSTS7000215", "wrong secret")
        check("Bad~Secret~9" not in err, "client secret leaked")
    nr_id, nr_secret = info["app_norole"]
    async with connect(url, {**dv, "X-Azure-Client-Id": nr_id, "X-Azure-Client-Secret": nr_secret}) as c:
        await expect_error(c, "list_agents", {}, "security role", "app without a role")

    async with connect(url, {**dv, "X-CopilotStudio-Secret": info["hr"].secret}) as c:
        r = await call(c, "check_connection")
        check(r["chat"]["ok"] and r["chat"]["mode"] == "secret" and r["manage"]["ok"] and
              r["manage"]["organization_id"] == w.org_id, f"check_connection: {r}")

        la = await call(c, "list_agents")
        names = [a["name"] for a in la["agents"]]
        check(la["returned"] == 6 and names[0] == "HR Helpdesk", f"list agents (paged, newest first): {names}")
        hr = next(a for a in la["agents"] if a["name"] == "HR Helpdesk")
        check(hr["status"] == "Provisioned" and hr["published"] and hr["published_by"] == "Megan Bowen" and
              hr["language"] == "English" and hr["authentication"] == "Authenticate with Microsoft", f"agent view: {hr}")
        sales = next(a for a in la["agents"] if a["name"] == "Sales Coach")
        check(sales["published"] is False, "unpublished agent")
        r = await call(c, "list_agents", {"name_contains": "help"})
        check(sorted(a["name"] for a in r["agents"]) == ["HR Helpdesk", "IT Helpdesk"], f"filter: {r}")
        r = await call(c, "list_agents", {"name_contains": "O'Brien"})
        req = [x for x in w.requests if x["kind"] == "dataverse" and x["path"].endswith("/bots")][-1]
        check(r["returned"] == 0 and "O''Brien" in req["params"]["$filter"], f"quoting: {req['params']}")
        check("odata.include-annotations" in req["prefer"], "formatted values requested")

        g = await call(c, "get_agent", {"agent": "HR Helpdesk"})
        check(g["topics"] == 5 and g["topics_on"] == 4, f"topic counts: {g}")
        g = await call(c, "get_agent", {"agent": "cr1a2_itHelpdesk"})
        check(g["agent"]["name"] == "IT Helpdesk" and g["topics"] == 2, "by schema name")
        g = await call(c, "get_agent", {"agent": w.bot("Old Bot")["botid"]})
        check(g["agent"]["status"] == "Deprovisioned" and g["agent"]["active"] is False, f"by id: {g}")
        await expect_error(c, "get_agent", {"agent": "Twin"}, "2 agents are named", "ambiguous agent")
        await expect_error(c, "get_agent", {"agent": "Nope"}, "No agent named", "unknown agent")

        t = await call(c, "list_topics", {"agent": "HR Helpdesk"})
        check([x["name"] for x in t["topics"]] == ["Escalate", "Greeting", "Leave policy", "Old classic topic", "Payroll"],
              f"topics: {[x['name'] for x in t['topics']]}")
        check([x["on"] for x in t["topics"]] == [True, True, True, True, False], "topic on/off")

        tr = await call(c, "list_conversation_transcripts", {"agent": "HR Helpdesk"})
        check(tr["returned"] == 2 and all(x["agent"] == "HR Helpdesk" for x in tr["transcripts"]), f"transcripts 7d: {tr}")
        check(tr["transcripts"][0]["started"] > tr["transcripts"][1]["started"], "newest first")
        tr_all = await call(c, "list_conversation_transcripts", {})
        check(tr_all["returned"] == 3, f"all agents 7 days: {tr_all['returned']}")
        tr90 = await call(c, "list_conversation_transcripts", {"agent": "HR Helpdesk", "days": 90})
        check(tr90["returned"] == 3, "90 days")
        one = await call(c, "get_conversation_transcript", {"transcript_id": tr["transcripts"][0]["transcript_id"]})
        check([(m["from"], m["text"]) for m in one["messages"]] == [
            ("user", "How many leave days do I get?"), ("agent", "Full-time employees get 24 days."), ("user", "Thanks")]
              and one["outcome"] == "Resolved" and one["messages"][0]["at"].startswith("20"), f"transcript: {one}")
        await expect_error(c, "get_conversation_transcript", {"transcript_id": "abc"}, "GUID", "bad transcript id")
        await expect_error(c, "publish_agent", {"agent": "Sales Coach"}, "turned off", "publish disabled by default")
        check(not w.publishes, "nothing published while disabled")

    async with connect(url, {"X-Dataverse-Url": w.base, "X-Dataverse-Token": "Bearer " + info["user_token"]}) as c:
        r = await call(c, "list_agents", {"limit": 3})
        check(r["returned"] == 3, "user token + limit")

    async with connect(url_publish, dv) as c:
        p = await call(c, "publish_agent", {"agent": "Sales Coach"})
        check(p["published_on_before"] is None and p["published_on_now"] and w.publishes == [w.bot("Sales Coach")["botid"]],
              f"publish: {p}")


def json_test(tools: set[str]):
    reg = json.loads((PKG / "copilot_studio_mcp.json").read_text(encoding="utf-8"))
    check(set(reg) == {"transport", "url", "headers"}, f"JSON keys: {sorted(reg)}")
    check(reg.get("transport") == "streamable_http", "JSON transport")
    check(str(reg.get("url", "")).startswith("https://") and reg["url"].endswith("/mcp"), f"JSON url: {reg.get('url')}")
    check(set(reg.get("headers", {})) == {"X-CopilotStudio-Secret", "X-Dataverse-Url", "X-Azure-Tenant-Id",
                                          "X-Azure-Client-Id", "X-Azure-Client-Secret"}, f"JSON headers: {reg.get('headers')}")
    check(len(tools) == 11, f"expected 11 tools, got {sorted(tools)}")


if __name__ == "__main__":
    unit_tests()
    w, info = fake_copilot.demo_world()
    srv, base = fake_copilot.start(w)
    env = fake_copilot.test_env(base)
    p1, url = start_connector(env)
    p2, url_publish = start_connector({**env, "COPILOT_ALLOW_PUBLISH": "true"})
    try:
        for part in (lambda: chat_tests(url, w, info), lambda: manage_tests(url, url_publish, w, info)):
            try:
                asyncio.run(part())
            except Exception as exc:  # an unexpected error is a failure too; report it plainly
                tb = traceback.extract_tb(exc.__traceback__)[-1]
                failures.append(f"stopped early with an unexpected error at line {tb.lineno}: {str(exc)[:300]}")

        async def names():
            async with connect(url, {}) as c:
                return {t.name for t in await c.list_tools()}
        json_test(asyncio.run(names()))
    finally:
        for p in (p1, p2):
            p.terminate()
            p.wait(10)
        srv.shutdown()
    print("copilot-studio: " + ("PASS" if not failures else "FAIL\n  " + "\n  ".join(failures)))
    sys.exit(1 if failures else 0)
