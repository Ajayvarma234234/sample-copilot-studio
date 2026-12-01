# Microsoft Copilot Studio MCP connector (FastMCP, Streamable HTTP)

One connector, two jobs:

- **Chat** with a published Copilot Studio agent (for example an HR or IT helpdesk agent): ask a question, get the
  agent's answer (text, Adaptive Card text, suggested replies), and continue the same conversation.
- **Manage** agents in a Power Platform environment: list agents and their publish status, see topics, and read
  conversation transcripts. Publishing is available but **off by default** (see below).

HTTP only (no npx, no stdio). Nothing is stored between calls and every call uses a fresh connection, so callers never
share credentials. Secrets never appear in error messages.

## Headers

| For | Header | Where to find it |
|---|---|---|
| Chat | `X-CopilotStudio-Secret` | Copilot Studio → your agent → **Settings → Security → Web channel security** → copy a secret |
| Chat (alternative) | `X-CopilotStudio-Token-Endpoint` | Copilot Studio → your agent → **Channels → Mobile app** → Token endpoint (only for agents *without* web channel security) |
| Chat (optional) | `X-DirectLine-Region` | `global` (default), `europe` or `india` |
| Manage | `X-Dataverse-Url` | Power Platform admin center → **Environments** → your environment → **Environment URL** (e.g. `https://contoso.crm.dynamics.com`) |
| Manage | `X-Azure-Tenant-Id`, `X-Azure-Client-Id`, `X-Azure-Client-Secret` | An Azure app registration that has an **application user** in that environment (see below) |
| Manage (alternative) | `X-Dataverse-Token` | An access token for the environment (short-lived; good for tests) |

A secret belongs to **one** agent, so one connector entry in the portal chats with one agent. Chat and manage headers
are independent: send only chat headers, only manage headers, or both.

## Connection config for the workflow designer (copilot_studio_mcp.json)

```json
{
  "transport": "streamable_http",
  "url": "https://<copilot-studio-mcp-host>/mcp",
  "headers": {
    "X-CopilotStudio-Secret": "<agent-web-channel-security-secret>",
    "X-Dataverse-Url": "https://<your-environment>.crm.dynamics.com",
    "X-Azure-Tenant-Id": "<directory-tenant-id>",
    "X-Azure-Client-Id": "<application-client-id>",
    "X-Azure-Client-Secret": "<client-secret-value>"
  }
}
```

Leave out the chat header or the manage headers if that half isn't needed.

## Tools

| Tool | What it does |
|---|---|
| `check_connection` | Shows which half works with the headers given (chat, manage) and whether publishing is enabled |
| `ask_agent` | Send a message, wait for the agent's full answer; returns `conversation_id` + `watermark` to continue |
| `start_conversation` | Start a conversation and return the agent's greeting |
| `get_conversation_messages` | Read a conversation (e.g. pick up an answer that took longer than `ask_agent` waited) |
| `end_conversation` | Tell the agent the conversation is over |
| `list_agents` | Agents in the environment, status, published or not, when and by whom |
| `get_agent` | One agent's details plus how many topics it has (and how many are on) |
| `list_topics` | An agent's topics: name, description, on/off |
| `list_conversation_transcripts` | Recent transcripts (all agents or one), newest first |
| `get_conversation_transcript` | One transcript as user / agent messages, plus the session outcome |
| `publish_agent` | Publish an agent's latest changes (**off unless the server sets `COPILOT_ALLOW_PUBLISH=true`**) |

**Continuing a chat:** the server keeps no conversation state. Each `ask_agent` answer includes `conversation_id`
and `watermark`; pass both back in the next `ask_agent` call to continue. (With a token endpoint, also pass back
`conversation_token`.)

**Why publishing is off by default:** it uses Dataverse's `PvaPublish` action, which Microsoft documents as "for
internal use only", so it may change without notice. Publishing from Copilot Studio is the supported way.

**Transcripts** are not written for Teams-only or developer environments, and appear some time after a conversation.

## Setting up the app registration for "manage" (your admin does this once)

1. Microsoft Entra admin center → **App registrations** → **New registration** → copy the **Directory (tenant) ID**
   and **Application (client) ID** → **Certificates & secrets** → **New client secret** → copy the **Value**.
2. Power Platform admin center → your environment → **Settings → Users + permissions → Application users** →
   **New app user** → pick the app → give it a security role that can read Copilot Studio agents and transcripts
   (your admin will know the right role for your company).

## Files

| File | Purpose |
|---|---|
| `copilot_studio_mcp/copilot_studio_mcp.py` | The connector (11 tools) |
| `copilot_studio_mcp/copilot_studio_mcp.json` | Connection config for the workflow designer |
| `requirements.txt` | Dependencies |
| `tests/test_copilot_studio.py` | Automated tests over real HTTP against a fake Copilot Studio |
| `tests/fake_copilot.py` | The fake (agents over Direct Line, token endpoint, Dataverse, sign-in) for tests and the demo |
| `try_copilot_studio.py` | One command: demo with the fake, or a real check against your agent / environment |
| `.github/workflows/ci.yml` | CI pipeline: install, import check, JSON check, tests, demo |

---

## Step 1. Python 3.12

Use 64-bit Python **3.12 or 3.13** (3.15 does not work yet). Check with `py -0`.

## Step 2. Open PowerShell in this folder

Open the folder in File Explorer, click the address bar, type `powershell`, press Enter.

## Step 3. Create the environment and install

    py -3.12 -m venv .venv
    .\.venv\Scripts\Activate.ps1
    python -m pip install --upgrade pip
    $env:PYTHONUTF8 = 1
    pip install -r requirements.txt

## Step 4. Automated test

    python tests\test_copilot_studio.py

Last line: `copilot-studio: PASS` (takes about half a minute because the fake agents answer with realistic delays).
Lines saying "Error calling tool" are expected (the test sends bad input on purpose).

## Step 5. Demo (no account needed)

    python try_copilot_studio.py

Chats with a fake "HR Helpdesk" agent (greeting, a multi-part answer with a card, a follow-up in the same
conversation), then lists agents, topics and a transcript. Ends with `OK: the Copilot Studio connector works.`

## Step 6. Real check

Chat with one of your agents (asks for the secret, which is not shown):

    python try_copilot_studio.py --secret --ask "What can you help me with?"

Manage, read-only (asks for the client secret):

    python try_copilot_studio.py --dataverse https://yourorg.crm.dynamics.com --tenant <tenant-id> --client-id <client-id>

Replace everything in `< >` (including the `< >`) with your real values.

## Step 7. Run it as a server

From the top folder of the repo:

    python -m copilot_studio_mcp.copilot_studio_mcp

Serves `http://0.0.0.0:8000/mcp` (health check: `curl.exe http://localhost:8000/health`).

## Settings (environment variables, set by whoever deploys it)

- `HOST`, `PORT`: bind address (default `0.0.0.0:8000`).
- `COPILOT_ALLOW_PUBLISH=true`: enables `publish_agent`.
- `DATAVERSE_ALLOWED_HOSTS` (default `*.dynamics.com`), `TOKEN_ENDPOINT_ALLOWED_HOSTS`
  (default `*.api.powerplatform.com`): which addresses callers may point at.
- `DIRECTLINE_BASE`, `MS_LOGIN_BASE`: only for special clouds.
- `COPILOT_ALLOW_HTTP`, `COPILOT_ALLOW_PRIVATE`: testing only (the demo and tests use them).

## Before raising the PR

1. `python tests\test_copilot_studio.py` passes.
2. `python try_copilot_studio.py` ends with `OK:`.
3. Ideally, Step 6 works against a real agent and environment.
4. The CI pipeline on GitHub shows a green tick.
