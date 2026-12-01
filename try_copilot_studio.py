"""Try the Copilot Studio connector end to end with ONE command.

    python try_copilot_studio.py
        Demo mode: starts a fake Copilot Studio (agents, Direct Line, Dataverse) on your machine. No account needed.

    REAL CHAT with one of your agents (asks for the secret; it is not shown):
    python try_copilot_studio.py --secret --ask "What is the leave policy?"
    python try_copilot_studio.py --token-endpoint "https://...api.powerplatform.com/.../directline/token?api-version=..." --ask "Hi"

    REAL MANAGE (read-only) for an environment:
    python try_copilot_studio.py --dataverse https://contoso.crm.dynamics.com --tenant <tenant-id> --client-id <app-id>
    python try_copilot_studio.py --dataverse https://contoso.crm.dynamics.com --dv-token
        (asks for the client secret or the token; neither is shown)

    Chat and manage options can be combined. Nothing is published or changed.
    --region europe|india picks a regional Direct Line. --url uses an already-running connector.
"""
import argparse
import asyncio
import getpass
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "tests"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_health(base: str, seconds: int = 30) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=2) as r:
                return r.status == 200
        except OSError:
            time.sleep(0.5)
    return False


async def call(c, tool, args=None):
    return json.loads((await c.call_tool(tool, args or {})).content[0].text)


def show_replies(replies: list[dict]) -> None:
    if not replies:
        print("    (no reply yet)")
    for r in replies:
        if r.get("text"):
            print(f"    agent: {r['text']}")
        for card in r.get("cards", []):
            for line in card["text"].splitlines():
                print(f"    [card] {line}")
        if r.get("suggested_replies"):
            print(f"    [suggested] {' | '.join(r['suggested_replies'])}")


async def run(url: str, headers: dict, args, demo: bool) -> int:
    async with Client(StreamableHttpTransport(url, headers=headers), timeout=180) as c:
        step = 1
        check = await call(c, "check_connection")
        print(f"[{step}] Connection check: chat {'OK' if check['chat']['ok'] else 'not set up'}, "
              f"manage {'OK' if check['manage']['ok'] else 'not set up'}")
        for side in ("chat", "manage"):
            if not check[side]["ok"] and "No " not in check[side]["error"]:
                print(f"    {side}: {check[side]['error']}")
        print()
        ok = True

        if check["chat"]["ok"]:
            step += 1
            if demo:
                g = await call(c, "start_conversation")
                print(f"[{step}] Greeting:")
                show_replies(g["greeting"])
                step += 1
            question = args.ask or "Hello"
            r = await call(c, "ask_agent", {"message": question})
            print(f"[{step}] You: {question}")
            show_replies(r["replies"])
            if r.get("note"):
                print(f"    note: {r['note']}")
            if demo:
                step += 1
                r2 = await call(c, "ask_agent", {"message": "Thanks, and sick days?", "conversation_id": r["conversation_id"],
                                                 "watermark": r["watermark"]})
                print(f"[{step}] Follow-up in the same conversation (conversation_id + watermark):")
                show_replies(r2["replies"])
                ok = ok and len(r["replies"]) == 2 and "message #2" in r2["replies"][0]["text"]
            print()

        if check["manage"]["ok"]:
            step += 1
            la = await call(c, "list_agents", {"limit": 10})
            print(f"[{step}] Agents in {la['environment']}: {la['returned']}")
            for a in la["agents"]:
                pub = f"published {a['published_on'][:10]}" if a["published"] else "not published"
                print(f"    - {a['name']} ({a['status']}, {pub})")
            if la["agents"]:
                first = args.agent or la["agents"][0]["name"]
                step += 1
                t = await call(c, "list_topics", {"agent": first})
                print(f"\n[{step}] Topics in '{first}': {t['returned']}")
                for x in t["topics"][:10]:
                    print(f"    - {x['name']} ({'on' if x['on'] else 'off'})")
                step += 1
                tr = await call(c, "list_conversation_transcripts", {"agent": first, "days": 7, "limit": 5})
                print(f"\n[{step}] Conversation transcripts for '{first}' in the last 7 days: {tr['returned']}")
                if tr["transcripts"]:
                    one = await call(c, "get_conversation_transcript",
                                     {"transcript_id": tr["transcripts"][0]["transcript_id"], "max_messages": 6})
                    print(f"    Latest ({one['started']}, outcome: {one['outcome']}):")
                    for m in one["messages"]:
                        print(f"      {m['from']}: {m['text']}")
                if demo:
                    ok = ok and la["returned"] == 6 and t["returned"] == 5 and tr["returned"] == 2
            print()

        if not (check["chat"]["ok"] or check["manage"]["ok"]):
            print("FAIL: neither chat nor manage worked. See the messages above.")
            return 1
        if demo and not ok:
            print("FAIL: an answer was not what the demo data should give.")
            return 1
        print("OK: the Copilot Studio connector works.")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--secret", action="store_true", help="chat using the agent's web channel secret (asked for)")
    ap.add_argument("--token-endpoint", help="chat using the agent's token endpoint URL")
    ap.add_argument("--region", choices=["global", "europe", "india"], help="Direct Line region")
    ap.add_argument("--ask", help="what to ask the agent (default 'Hello')")
    ap.add_argument("--dataverse", help="environment URL, e.g. https://contoso.crm.dynamics.com")
    ap.add_argument("--tenant", help="Directory (tenant) ID, for --dataverse with an app registration")
    ap.add_argument("--client-id", help="Application (client) ID, for --dataverse with an app registration")
    ap.add_argument("--dv-token", action="store_true", help="use a Dataverse access token (asked for)")
    ap.add_argument("--agent", help="agent name for the topics/transcripts steps (default: the first listed)")
    ap.add_argument("--url", help="an already-running connector, e.g. http://localhost:8000/mcp")
    args = ap.parse_args()

    demo = not (args.secret or args.token_endpoint or args.dataverse)
    env = {**os.environ, "HOST": "127.0.0.1"}
    srv = None
    headers: dict[str, str] = {}
    if demo:
        import fake_copilot
        w, info = fake_copilot.demo_world()
        srv, base = fake_copilot.start(w)
        env.update(fake_copilot.test_env(base))
        cid, secret = info["app"]
        headers = {"X-CopilotStudio-Secret": info["hr"].secret, "X-Dataverse-Url": base, "X-Azure-Tenant-Id": w.tenant,
                   "X-Azure-Client-Id": cid, "X-Azure-Client-Secret": secret}
        args.ask = "What is the leave policy?"
        args.agent = "HR Helpdesk"
        print("Demo mode: a fake Copilot Studio with agents 'HR Helpdesk' and 'IT Helpdesk' is running on your machine.\n")
    else:
        if args.secret:
            headers["X-CopilotStudio-Secret"] = getpass.getpass("Agent web channel secret (not shown): ").strip()
        elif args.token_endpoint:
            headers["X-CopilotStudio-Token-Endpoint"] = args.token_endpoint
        if args.region:
            headers["X-DirectLine-Region"] = args.region
        if args.dataverse:
            headers["X-Dataverse-Url"] = args.dataverse
            if args.dv_token:
                headers["X-Dataverse-Token"] = getpass.getpass("Dataverse access token (not shown): ").strip()
            elif args.tenant and args.client_id:
                headers.update({"X-Azure-Tenant-Id": args.tenant, "X-Azure-Client-Id": args.client_id,
                                "X-Azure-Client-Secret": getpass.getpass("Client secret value (not shown): ")})
            else:
                print("With --dataverse, give --tenant and --client-id, or --dv-token.")
                return 2

    proc = None
    url = args.url
    try:
        if not url:
            port = free_port()
            env["PORT"] = str(port)
            proc = subprocess.Popen([sys.executable, "-m", "copilot_studio_mcp.copilot_studio_mcp"], cwd=HERE, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if not wait_health(f"http://127.0.0.1:{port}"):
                print("The connector did not start. Run  python -m copilot_studio_mcp.copilot_studio_mcp  to see the error.")
                return 1
            url = f"http://127.0.0.1:{port}/mcp"
        try:
            return asyncio.run(run(url, headers, args, demo))
        except Exception as exc:
            print(f"\nFAIL: {str(exc)[:500]}")
            return 1
    finally:
        if proc:
            proc.terminate()
        if srv:
            srv.shutdown()


if __name__ == "__main__":
    sys.exit(main())
