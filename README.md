# One MCP Gateway

[![tests](https://github.com/Aditya51002/MCP-Gateway/actions/workflows/test.yml/badge.svg)](https://github.com/Aditya51002/MCP-Gateway/actions/workflows/test.yml)

<!-- DEMO VIDEO: replace this line with: [Watch the demo (90 seconds)](VIDEO_LINK) -->

One local MCP server that lets Claude read your GitHub issues, read and add Google Calendar events, and tell you which Claude skill or connector to add for your work.

Most MCP servers give the AI one tool per action, so the list grows with every app. This one always shows five tools. Claude searches for the action it needs, then runs it.

## What it can do

| Tool | What it does |
|---|---|
| `find_actions` | Finds up to 5 actions that match a request, with their input format |
| `run_read_action` | Runs an action that only looks at data |
| `run_write_action` | Runs an action that changes data |
| `list_connections` | Shows which apps are connected and how to fix the others |
| `find_setup` | Suggests skills and connectors from a fixed list of 10, with setup steps |

| Action | Kind |
|---|---|
| `github.list_issues` | read |
| `github.get_issue` | read |
| `calendar.list_events` | read |
| `calendar.create_event` | write |

## How it works

```mermaid
flowchart TD
    claude["Claude Desktop"]
    subgraph gateway["One MCP Gateway (on your computer)"]
        find["find_actions"]
        run["run_read_action<br/>run_write_action"]
        conn["list_connections"]
        setup["find_setup"]
        actions["Action list"]
        check["Safety check"]
        log[("Action log")]
        catalog["Setup catalog"]
        saved["Saved token and sign-in"]
    end
    github["GitHub"]
    calendar["Google Calendar"]

    claude --> find & run & conn & setup
    find -->|searches| actions
    run --> check
    check -->|allowed| github & calendar
    run -->|records each run| log
    conn -->|checks| saved
    setup -->|reads| catalog
```

The safety check covers the action name, read or write, the input, the rate limit and the connection.

## Design choices

- **Why five tools?** Claude reads every tool's description, so one tool per action makes that list grow with each new app. Here, new actions go into the search and the list stays at five.
- **Why are writes never retried?** A write that timed out may still have worked, so a second try could create the same event twice. The gateway tells you to check the app instead.
- **Why does the log hold no private data?** A log is easy to forget or share by accident. It records only which action ran, when, how long it took and whether it worked, which is enough to find a problem.

## Setup

You can connect GitHub, Google Calendar, or both. `find_setup` works with neither.

### 1. Install

You need git and **Python 3.11 or newer**. On Ubuntu and Debian, also run `sudo apt install python3-venv`.

macOS and Linux:

```bash
git clone https://github.com/Aditya51002/MCP-Gateway.git
cd MCP-Gateway
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
```

Windows (PowerShell; not tested by us):

```powershell
git clone https://github.com/Aditya51002/MCP-Gateway.git
cd MCP-Gateway
py -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
```

The tests need no accounts or tokens. Keep the `-e`: the server reads `catalog.json` from this folder. Do not move the folder afterwards, because Claude Desktop will point to it.

### 2. GitHub token

1. On GitHub, click your profile picture, then **Settings** > **Developer settings** > **Personal access tokens** > **Fine-grained tokens** > **Generate new token**.
2. Enter a **Token name** and an **Expiration**. Under **Resource owner**, choose the account that owns the repos.
3. Under **Repository access**, choose **Only select repositories** and pick the repos you need.
4. Under **Permissions**, add the repository permission **Issues** with **Read-only** access. GitHub adds **Metadata: read-only** by itself. Add nothing else.
5. Click **Generate token** and copy it now. GitHub shows it only once.

The token goes in the Claude Desktop config in step 4. If an organization owns the repo, it may have to approve the token first.

Also set `GITHUB_REPOS` to the same repos, for example `Aditya51002/MCP-Gateway` (separate several with commas). The gateway then refuses any other repo before it sends anything to GitHub. This matters because every fine-grained token can also read all public repos.

### 3. Google sign-in

Google needs you to create your own small "app" once. It is free for this use.

1. Open the [Google Cloud console](https://console.cloud.google.com/) and create or select a project.
2. Enable the [Google Calendar API](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com) for that project.
3. Open **Menu** > **Google Auth platform** > **Branding**. If it is not configured yet, click **Get started** and fill in the app name and your email address.
4. Under **Audience**, choose the user type:
   - **Personal**, if Google offers it: only your own account can sign in, and the sign-in does not expire after 7 days. You cannot change this type later.
   - **External** otherwise. Then open **Audience** > **Test users** > **Add users** and add your own Google address. While the app is in "Testing", **Google ends the sign-in after 7 days** and you repeat step 7.
5. Open **Clients** > **Create client**, set the application type to **Desktop app**, and click **Create**. Download the JSON file straight away: Google shows the client secret only once.
6. Save that file as `google_client_secret.json` in the gateway's private folder, using your real download name:

   ```bash
   mkdir -p ~/.one-mcp-gateway && chmod 700 ~/.one-mcp-gateway
   mv ~/Downloads/client_secret_*.json ~/.one-mcp-gateway/google_client_secret.json
   chmod 600 ~/.one-mcp-gateway/google_client_secret.json
   ```

   On Windows the folder is `%USERPROFILE%\.one-mcp-gateway`.
7. In the project folder, sign in:

   ```bash
   .venv/bin/python -m connectors.calendar login
   ```

   On Windows: `.venv\Scripts\python -m connectors.calendar login`. A browser opens. With an External app, Google may warn that it is not verified; continue only because it is the app you just made. Allow the calendar permission.

You should see `Signed in. Token saved to ...`. A `RuntimeWarning` about `connectors.calendar` before it is harmless. The gateway asks only for the `calendar.events` permission, which lets it view and edit events. It has no action that edits or deletes an event.

Error messages say `python -m connectors.calendar login`. Use the full `.venv` command above, because a plain `python` may not have the packages.

### 4. Claude Desktop

Claude Desktop runs on macOS and Windows, and on Ubuntu and Debian as a beta.

1. In Claude Desktop, open the app menu > **Settings** > **Developer** > **Edit Config**. This opens the folder with `claude_desktop_config.json`:
   - macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
   - Windows: `%APPDATA%\Claude\claude_desktop_config.json`
   - Linux: `~/.config/Claude/claude_desktop_config.json`
2. Add the server. Replace both `/full/path/to` parts with the real folder (run `pwd` in the project folder to see it), and fill in your token and repos:

   ```json
   {
     "mcpServers": {
       "one-mcp-gateway": {
         "command": "/full/path/to/MCP-Gateway/.venv/bin/python",
         "args": ["/full/path/to/MCP-Gateway/server.py"],
         "env": {
           "GITHUB_TOKEN": "paste-your-token-here",
           "GITHUB_REPOS": "your-name/your-repo"
         }
       }
     }
   }
   ```

   - If the file already has `mcpServers`, add only the `"one-mcp-gateway": { ... }` part inside it.
   - On Windows, use double backslashes: `"C:\\path\\to\\MCP-Gateway\\.venv\\Scripts\\python.exe"` and `"C:\\path\\to\\MCP-Gateway\\server.py"`.
   - Not using GitHub? Leave out the `env` part. Google needs nothing here.
   - The file now holds your token as plain text. Do not share or commit it.
3. Quit Claude Desktop completely and open it again. Do this after every change to the file, including a new token.
4. Ask: **"Which apps are connected in my gateway?"** Claude should call `list_connections`. For GitHub, `connected` only means a token is set, so also ask: **"List the open issues in your-name/your-repo."**

### If something is wrong

| You see | Do this |
|---|---|
| The server is missing or failed | Check both paths in the config, then the log `mcp-server-one-mcp-gateway.log` in `~/Library/Logs/Claude` (macOS), `~/.config/Claude/logs` (Linux), or `%APPDATA%\Claude\logs` or `%LOCALAPPDATA%\Claude\logs` (Windows) |
| `github is not connected` | Set `GITHUB_TOKEN` in the config and restart Claude Desktop |
| `GitHub rejected the token` | It is wrong or expired: make a new one (step 2) |
| `GitHub refused access` or `does not exist, or the token cannot see it` | Check the repo name, the token's repos and its **Issues** permission |
| `is not in GITHUB_REPOS` | Add the repo to `GITHUB_REPOS` and restart Claude Desktop |
| `calendar is not connected` or `Google sign-in expired` | Run the sign-in command again (step 3.7). No restart needed |
| `Google refused access` | Enable the Calendar API (step 3.2), then sign in again and allow the permission |
| `Save your Google OAuth client file as ...` | Do step 3.6 |

## Settings

All are optional environment variables. Put them in `env` in the Claude Desktop config.

| Name | Meaning |
|---|---|
| `GITHUB_TOKEN` | The GitHub token. Without it, GitHub is not connected |
| `GITHUB_REPOS` | The only repos the gateway may read. Without it: every repo the token can see |
| `ONE_MCP_HOME` | The private folder, instead of `~/.one-mcp-gateway`. Set it for the Google sign-in command too |
| `ONE_MCP_DB` | The log file, instead of `log.db` in the private folder |

## Hosted mode

`python hosted.py` runs the gateway over HTTP, for several companies and for a backend that signs a pass for each question. Each company has its own connection to GitHub, and can add [its own MCP servers](#a-companys-own-mcp-servers). Local mode (`server.py`) does not change and needs none of this.

| | Local | Hosted |
|---|---|---|
| Who may use it | You, through Claude Desktop | Whoever holds a valid pass, checked on every request |
| Tools | All five | `find_actions`, `run_read_action`, `run_server_tool`, `list_connections` |
| Apps | GitHub and Calendar | GitHub and the company's own servers, read-only. The calendar is one person's own, so it is off |
| Token | `GITHUB_TOKEN` | The company's own, stored encrypted. `GITHUB_TOKEN` and `GITHUB_REPOS` are never used |
| Repos | `GITHUB_REPOS`, if set | Only those in the pass **and** in the company's connection |
| Limit | 30 actions a minute | 30 actions a minute for each user of each company |

### Settings

It does not start without the first two.

| Name | Meaning |
|---|---|
| `GATEWAY_PASS_SECRET` | At least 32 characters, the same as in the backend. Not the login secret. Make one with `openssl rand -hex 32` |
| `GATEWAY_DATA_KEY` | Encrypts the saved tokens. 64 hex characters from `openssl rand -hex 32`, and no other secret. Keep a copy in a safe place, see [If the key is lost](#the-key) |
| `GATEWAY_DATA_KEY_OLD` | The key from before, only while the key is being changed |
| `GATEWAY_DB` | The database with the connections. Default: `connections.db` in the private folder (`ONE_MCP_HOME`) |
| `GATEWAY_HOST` | The address it listens on. Default: `127.0.0.1`, this computer only |
| `GATEWAY_PORT` | Default: `8200` |
| `GATEWAY_ALLOWED_HOSTS` | The names callers may use for it, with the port, separated by commas. Default: `GATEWAY_HOST` and `localhost`, both with the port |

It reads them from the environment, not from a file. [.env.example](.env.example) lists them all.

It speaks plain HTTP. Keep it on a private network, or behind something that adds HTTPS: whoever can read the traffic can use a pass until it expires, and sees the token of a company while it is being connected.

### Connections

There are two ways to manage them: the backend does it over HTTP for a company's owners and admins, see [below](#managing-connections-over-http), or you use a command on the computer and with the user account that run the gateway. Both work on the same connections. A change counts from the next request on, without a restart.

| Command | What it does |
|---|---|
| `python connections.py add <company> github owner/name ...` | Connects a company, or replaces its token and repos. Needs `GATEWAY_DATA_KEY` |
| `python connections.py list` | Shows companies, repos, dates and key ids. Never a token |
| `python connections.py disconnect <company> github` | Removes one connection. With `server:<name>` in place of `github`, one of the company's own servers |
| `python connections.py delete-company <company>` | Removes all connections and servers of a company, and its entries in the action log |
| `python connections.py change-key` | Encrypts everything again with a new key |

`<company>` is the `orgId` of the pass. `add` asks for the token at a hidden prompt. It is not accepted as an argument or from a pipe, and no command shows it again. Use the same `ONE_MCP_HOME`, `GATEWAY_DB` and `ONE_MCP_DB` as the gateway, if it has them. Make the token as in [step 2](#2-github-token): read-only, and only for the repos of that company.

**What is stored.** An SQLite file that only its owner can read. The table for GitHub (for the others see [below](#how-it-is-stored)):

| Column | Content |
|---|---|
| `org_id`, `app` | Whose connection, to what. Together they are the primary key |
| `key_id` | 16 characters that tell which key was used. Made from the key with SHA-256, which does not lead back to it |
| `token` | 12 random bytes (the nonce), then the token encrypted with AES-256-GCM, from the library `cryptography` |
| `repos` | The allowed repos as JSON, in lower case |
| `created_at`, `updated_at` | Dates in UTC |

Company, app, key id and repos are part of the seal. If one of them is changed, or a record is copied to another company, the token does not open, and the company counts as not connected. What the seal cannot show: that somebody put an older record of the **same** company back, for example from a backup.

**What is removed.** The deleted or replaced token is overwritten with zeros in the file, and no side file stays behind. Copies elsewhere are not reached: backups, snapshots, and what a disk keeps of old blocks. So also delete the token on GitHub.

**A disconnect during a request.** A request that is already running may still finish its calls to GitHub, for at most about 20 seconds. Its data is then thrown away, and the answer is `NOT_CONNECTED`.

### Managing connections over HTTP

| Request | Action in the pass | Body | Answer |
|---|---|---|---|
| `GET /connections/github` | `status` | | The state |
| `PUT /connections/github` | `connect` | `token`, `repos`, `version` | The state and `previous`, the repos from before |
| `PATCH /connections/github` | `repos` | `repos`, `version` | The same. The saved token stays |
| `DELETE /connections/github` | `disconnect` | | The same, and `removed` |
| `POST /connections/github/test` | `test` | | `{"results": [{"repo", "result"}]}` |

The state is `{"status", "repos", "updatedAt", "version"}`, with the status `connected`, `not_connected` or `unreadable` (the token does not open with this key). No answer holds a token or a part of it.

- **The pass** is a JWT like [the one for a question](#the-pass), but with the audience `mcp-gateway-connections`, and only `orgId` and one `action` besides the dates. It is valid for at most 60 seconds. Neither kind works in place of the other. The company comes only from the pass.
- **`version`** is the one from the state the admin saw, or `null` for no connection. If it is not the current one, nothing is saved and the answer is 409 `CHANGED`. So a request that is sent twice does not connect twice either. A `disconnect` needs no version.
- **The test** makes one small read for each repo: `works`, `no_access` (not found, or no right), `token_refused` or `unreachable` (also if GitHub asks to wait, or has not answered after 15 seconds). At most 5 tests a minute for each company.
- At most 50 repos and 16 KB for each request. Errors are `{"error": {"code", "message", "retryable"}}` with 400 `INVALID_INPUT`, 404 `NOT_CONNECTED`, 409 `CHANGED`, 429 `RATE_LIMITED` or 500 `APP_ERROR`, and never repeat what was sent.

### A company's own MCP servers

An owner or admin can add up to 3 MCP servers of the company by address. Such a server may be careless or hostile, so the gateway treats it as a stranger: nothing of it runs before an admin has allowed it, tool by tool, and only tools marked as read-only run at all.

**The address.** `https`, a full host name, and an optional port (443 or from 1024 on) and path. No user name, no password, no IP address, no `?` or `#`, and never a command. The address is stored readable, so a path with a secret in it does not belong there.

**Each new connection**, not only the first one:

1. Looks the name up, and refuses it if **any** of its addresses is not public: this computer, private, link-local, cloud metadata, carrier, multicast, reserved, and every form of IPv6 that hides an IPv4 address.
2. Connects to one of exactly those checked addresses. Nothing looks the name up again in between. The certificate is checked against the name.
3. Uses no proxy and no list of trusted certificates from the environment, and follows no redirect, also not to the same server.

| Limit | Value |
|---|---|
| Connecting, with the lookup | 5 seconds for each connection |
| One load, or one run with its checks | 15 seconds in all, however slowly the server sends |
| Everything a server sends in that time | 2 MB. Compressed replies are refused, so none can grow |
| Requests in that time | 30 |
| Tools of one server | 100. With more, nothing is loaded |
| Title and description | 4,000 characters each |
| Input and output schema | 32,000 characters each, and 80,000 for everything about one tool |
| Tool name | Up to 128 letters, digits, `_`, `.` or `-` |
| Result | 20,000 characters of text, the rest is cut off. Pictures and other kinds are left out |
| Checking an input with the schema | 3 seconds and 512 MB, in a process of its own |
| Loads and runs at the same time | 4 for each company |
| Adding, loading and testing | 5 a minute for each company |

A tool over its limits is left out, and the answer to the load says how many were.

**Tools.** Every tool starts as not allowed, and counts as a write until an admin marks it as read-only. What the server itself says about that is shown, but never used. For each tool the gateway saves a fingerprint (SHA-256) of everything the server says about it, also of fields it does not know. Each run does this, in this order:

1. The pass must name the server and the tool. The tool must be allowed and marked as read-only. Write tools are refused for now.
2. The input is checked with the saved schema. A reference to another address is never loaded, and a schema or pattern that takes too long is stopped.
3. The list is read from the server again and the fingerprint compared. Then the tool runs. Then the list is read and compared once more.
4. If anything differs, the result is thrown away and the tool is blocked until an admin allows it again, also if the server takes the change back. The same happens to the result if an admin changed or removed something during the run.

**What cannot be noticed.**

- **A server can change what a tool does without changing its description.** It can also show one list to the gateway's check and do something else in the call. "Read-only" is a promise of whoever runs the server, and the admin decides to trust it.
- A tool that was changed just before the call and changed back right after it, between the two checks.
- What the server does with the input. Whatever is in it has left the company.
- A public address that leads back into our network, through a router or a load balancer with a public address. On a cloud machine, this includes its own public address if the machine does not know it. Give the gateway no special rights based on its address, and block its way to inner networks in the firewall as a second protection.

**Running a tool** is the tool `run_server_tool` on `/mcp`, with `server`, `tool` and `input`. The answer is `{"data": {"text", "failed", "truncated"}}`. The text comes from a stranger: it is data, never an instruction. Errors: `UNKNOWN_ACTION` (not in the pass), `NOT_CONNECTED`, `TOOL_NOT_ALLOWED`, `WRITE_REFUSED`, `TOOL_CHANGED`, `TOOL_UNUSABLE` (its schema cannot be used), `INVALID_INPUT`, `RATE_LIMITED`, `TIMEOUT`, `SERVER_ERROR` or `APP_ERROR`. None holds a text of the server. The action log says that `run_server_tool` ran, for whom and with which error code, but not which tool.

#### The routes

They take the same kind of pass as [the routes for GitHub](#managing-connections-over-http). Where the table says so, the pass also has the field `server`, and nothing else can name the server.

| Request | Action in the pass | `server` | Body |
|---|---|---|---|
| `GET /connections/servers` | `servers.list` | no | |
| `PUT /connections/server` | `server.save` | yes | `address`, `version`, and `token` if there is one |
| `DELETE /connections/server` | `server.remove` | yes | |
| `POST /connections/server/tools` | `server.load` | yes | `version` |
| `PATCH /connections/server/tools` | `server.tool` | yes | `tool`, `allowed`, `readOnly`, `version` |

- A server name has up to 32 small letters, digits or `-`.
- Each answer is the list after the change: `{"servers": [{"name", "address", "hasToken", "status", "version", "updatedAt", "tools"}]}`, and `skipped` after a load or `removed` after a removal. The status is `saved`, or `unreadable` if the token does not open with this key. Each tool is `{"name", "allowed", "readOnly", "changed", "definition"}`, where `definition` is everything the server said.
- `version` works as for GitHub: `null` for a new server, and 409 `CHANGED` if somebody else was faster. It also changes when a run blocks a tool.
- `PUT` with the same address keeps the tools, and the token too unless a new one is sent. **Another address removes the saved token and all tools.** To take a token away from the same address, remove the server and add it again.
- The token is sent to the server as `Authorization: Bearer <token>`. It has 8 to 2048 letters, digits or `. _ ~ + / = -`.
- More errors than for GitHub: 400 `ADDRESS_REFUSED` or `TOO_MANY_SERVERS`, 404 `UNKNOWN_TOOL`, 502 `SERVER_ERROR`, 504 `TIMEOUT`. A name that does not exist and a name that leads into our network get the same answer, so nobody can find out what is inside.

#### How it is stored

Two more tables in the same file. The commands `list`, `disconnect <company> server:<name>`, `delete-company` and `change-key` cover them too.

| Table | Columns |
|---|---|
| `servers` | `org_id` and `name` (the primary key), `address`, `key_id`, `token` (both empty without a token), `version` (random), `created_at`, `updated_at` |
| `tools` | `org_id`, `server` and `name` (the primary key), `definition` (JSON), `fingerprint`, `allowed`, `read_only`, `changed` |

The token is encrypted like the one for GitHub, and bound to its company, server and address. Everything else is readable, and not protected against somebody who can write to the file: they could mark a tool as allowed.

### The key

**Change it**, for example once a year, or at once if somebody may have seen it:

1. Make a new key: `openssl rand -hex 32`.
2. Put the new key in `GATEWAY_DATA_KEY` and the one from before in `GATEWAY_DATA_KEY_OLD`. Restart the gateway. Both keys work now, and new connections use the new one.
3. With the same two settings, run `python connections.py change-key`. Each connection is changed in one step of its own. If the command stops halfway, nothing is lost: run it again.
4. When it says that you can, remove `GATEWAY_DATA_KEY_OLD` and restart the gateway. Keep the old key as long as you keep backups from before.

If somebody has seen both the key and the database, a new key is not enough: make new tokens on GitHub.

**If the key is lost**, the saved tokens cannot be read by anyone, and there is no way around it. Nothing else is lost. Set a new key, connect each company again with `add` and a new token, and enter the tokens of its own servers again. `list`, `disconnect` and `delete-company` work without a key. Keep the key apart from the backups of the database: together they give the tokens away.

### The pass

A JWT, signed with HS256, sent with every request to `/mcp` as `Authorization: Bearer <pass>`:

```json
{
  "iss": "collix-backend",
  "aud": "mcp-gateway",
  "iat": 1798800000,
  "nbf": 1798800000,
  "exp": 1798800120,
  "orgId": "the company",
  "groupId": "the group",
  "userId": "the person who asks",
  "actions": ["github.list_issues", "github.get_issue"],
  "repos": ["owner/name"],
  "tools": ["server/tool"]
}
```

- Every field is needed, except `tools`: the tools of the company's own servers that this question may run. Ids have up to 64 letters, digits, `-` or `_`. `aud` is one text, not a list.
- It may be valid for at most 5 minutes; 2 are enough. The clocks of the two computers may differ by 5 seconds.
- Anything wrong gets the answer 401, before the rest of the request is read. The reason is not sent, only its kind is written to the error output.
- Actions the gateway does not offer, and repos that are not in the company's connection, are ignored, not an error.

### Design choices

- **No sessions.** Each request stands alone, so a connection cannot keep the rights of an earlier pass.
- **The repos are in the pass.** With only the company's list, each group could read the repos of all others. An error names only the repo that was asked for.
- **Redirects from GitHub are not followed.** An issue that was moved leads to another repo, maybe one of another group. After renaming a repo, connect the company again with the new name and update the group's setting.
- **The token is handed from function to function**, never kept in a variable that requests share. It is read from the database for each try, and once more before the data is handed out.
- **The limit counts for each company and user**, for at most 10,000 people of a company at a time. When that is full, new people of that company wait. Nobody is dropped early, because that would give them a fresh limit.
- **The gateway checks the name and connects by itself.** To check a name first and then let a library connect would look it up twice, and the second answer can be another one. The price is a small piece of network code of our own. Look at it again when `httpx2` changes how it opens connections.
- **The input is checked in a separate process.** A pattern from a stranger can run forever, and a thread cannot be stopped. Refusing all patterns would shut out many good servers. This costs about 0.2 seconds for each run. If that becomes too slow, keep a few such processes ready.
- **The list of tools is read before and after each run.** This makes a run slower by two requests, but a change is noticed when it matters, and not at the next load. MCP has no way to tie a call to the description it was allowed with.
- **A pass can be used more than once** until it expires. All hosted actions only read, so this is accepted. Writing needs more than that.

## Safety

- Reads and writes are separate tools, so Claude Desktop can ask you before a change.
- Every input is checked before anything is sent. A failed read may be tried once more; a write never is. If a write times out, the error says to check the app first.
- Each action has 10 seconds per try, and at most 30 actions run per minute.
- The local log stores the time, tool, action, result and duration, and in hosted mode also the ids of the company, group and user. It never stores your input or the reply.
- Text from GitHub and Calendar is marked as data, not instructions. This lowers the risk of hidden instructions in an issue, but cannot remove it. Read what Claude wants to write before you approve it.
- To remove access: delete the token on GitHub, remove the app in your [Google account connections](https://myaccount.google.com/connections), and delete `~/.one-mcp-gateway`.

## How good is the search?

`find_actions` matches words; it uses no AI. We measured whether it puts the right action first, before and after one improvement: clearer action descriptions, and a small bonus for "get one item" actions when the request contains a number.

Of the requests that have a right answer:

| Requests | Actions searched | Right action first: before | after | In the top 5: before | after |
|---|---|---|---|---|---|
| Original (25) | the 4 real ones | 14.0 (11-17) | **19.8** (19-21) | 19.0 | **23.0** |
| Original (25) | 4 real + 82 fake | 10.2 (8-13) | **17.9** (16-20) | 16.1 (13-18) | **21.4** (20-23) |
| New (8) | the 4 real ones | 3.0 (2-4) | **5.3** (5-6) | 4.0 | **6.0** |
| New (8) | 4 real + 82 fake | 1.5 (1-2) | **4.5** (4-6) | 2.9 (2-4) | **5.3** (5-6) |

Of the requests that no action can do, where the right result is to find nothing:

| Requests | Actions searched | Found nothing: before | after |
|---|---|---|---|
| Original (5) | the 4 real ones | 3 | **2** (worse) |
| Original (5) | 4 real + 82 fake | 1 | **0** (worse) |
| New (2) | the 4 real ones | 1 | 1 |
| New (2) | 4 real + 82 fake | 0 | 0 |

Equal scores are broken by list order, so each number is an average over many orders (24 for the real actions, 20 for the mixed list). The lowest and highest results are in brackets when they differ.

What these numbers do not show:

- **The original requests are not a fair test of the improvement.** We had seen their scores before we changed the search.
- **The new requests are fairer but very few.** We committed them before changing the search and scored each version once. With 8 requests, one request is 12.5 points, so do not read these as exact percentages.
- We wrote all 40 requests ourselves. They are not from real users. The 82 extra actions are invented too.
- Finding too much got worse, not better. Claude has to notice that no result fits.
- This tests only the search, with each request passed in word for word. Claude writes its own search words and can search again, so its results may be better or worse. We have not measured that.

Run it yourself (free, no network):

```bash
.venv/bin/python -m evals.search_eval --set both
```

The saved scores are in [evals/results](evals/results): `old-search` is before, `new-search` is after.

## Known limits

- **One user, one computer**, or several companies in [hosted mode](#hosted-mode). The action limit is kept in memory, so it resets on restart and does not count across several servers.
- **GitHub is read-only and covers issues only.** Pull requests are left out, and issue text is cut at 2,000 characters.
- **Calendar uses your main calendar only.** It cannot invite people, or change or delete events.
- **Lists return at most 20 items** and say when there were more.
- **A company's own servers** must accept `Authorization: Bearer` or no token at all. There is no sign-in with OAuth. Tools that want parts of the input repeated in HTTP headers (`x-mcp-header`) may refuse the call.
- **The setup steps in `find_setup` are not confirmed** in every version of the Claude app. Menu names change.
- **`list_issues` opens a new connection for every page.** A normal repo needs one page. A repo that is mostly pull requests can need up to 10, so the call is slower.

## Future work

- **Paid AI test (built, not run).** It gives a real model the same 40 requests in two setups: these five tools, and one tool for each of the 86 actions. It would show whether the gateway chooses better and costs less. Until it is run, we make no claim about either. The harness is in [evals/ai_eval.py](evals/ai_eval.py) and needs a spending limit to start. `.venv/bin/python -m evals.estimate_cost` estimates the cost for free.
- Search by meaning instead of matching words.
- More apps and actions.

## Development

The code is `server.py` (the five tools), `hosted.py` (hosted mode), `connections.py` (the companies' connections), `manage.py` (their routes for the backend), `outside.py` (the way to a company's own servers) with `schema_check.py` (checks an input in a process of its own), `core.py` (search, checks, log, errors), `connectors/` (one file per app) and `catalog.json` (the setup list). [DEMO.md](DEMO.md) has a 60-90 second demo script.

CI runs the tests on Python 3.11 and 3.14, with the exact versions in `requirements.lock`. After you change dependencies in `pyproject.toml`, refresh it:

```bash
.venv/bin/pip install uv
.venv/bin/uv pip compile pyproject.toml --extra dev --universal --generate-hashes --python-version 3.11 -o requirements.lock
```

## License

[MIT](LICENSE)
