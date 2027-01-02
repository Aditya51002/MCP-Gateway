"""Hosted mode over real HTTP messages, with a stand-in for GitHub and made-up companies."""
import asyncio
import base64
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
import jwt
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

import connections
import core
import hosted
from connectors import calendar, github
from core import GatewayError

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).parent.parent
SECRET = "made-up-pass-secret-for-the-tests-only"
URL = "http://127.0.0.1:8200/mcp"
ENV = {"GATEWAY_PASS_SECRET": SECRET, "GATEWAY_DATA_KEY": "00112233445566778899aabbccddeeff" * 2,
       # Settings of local mode, which hosted mode must never use.
       "GITHUB_TOKEN": "ghp_LOCAL_ONLY", "GITHUB_REPOS": "other/thing"}
READS = ["github.list_issues", "github.get_issue"]
LIST = {"action_id": "github.list_issues", "input": {"owner": "tea", "repo": "web"}}


def claims(**changes):
    now = int(time.time())
    return {"iss": "collix-backend", "aud": "mcp-gateway", "iat": now, "nbf": now, "exp": now + 120, "orgId": "tea-shop",
            "groupId": "g1", "userId": "asha", "actions": READS, "repos": ["tea/web"]} | changes


def signed(key=SECRET, algorithm="HS256", without=(), **changes):
    return jwt.encode({k: v for k, v in claims(**changes).items() if k not in without}, key, algorithm)


def issue(number, repo):
    return {"number": number, "title": f"An issue of {repo}", "state": "open", "html_url": f"https://github.com/{repo}/issues/{number}", "user": {"login": "b"},
            "labels": [], "created_at": "c", "updated_at": "u", "body": "text"}


@pytest.fixture(autouse=True)
def stand_in(monkeypatch):
    """GitHub answers slowly enough for requests to overlap."""
    for name in ("JWT_SECRET", "GATEWAY_DATA_KEY_OLD", "GATEWAY_DB", "GATEWAY_HOST", "GATEWAY_PORT", "GATEWAY_ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    connections.Store(connections.store_path(), connections.read_keys()[0]).add("tea-shop", "github", "ghp_FAKE", ["tea/web", "tea/app", "tea/secret-plans"])
    asked = []

    async def answer(request):
        asked.append(request.url.path)
        assert request.headers["authorization"] == "Bearer ghp_FAKE"
        await asyncio.sleep(0.02)
        _, _, owner, repo, *rest = request.url.path.split("/")
        return httpx2.Response(200, json=[issue(1, f"{owner}/{repo}")] if rest == ["issues"] else issue(int(rest[1]), f"{owner}/{repo}"))
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    core.register("github", github.ACTIONS, github.status, github.FIX)
    core.register("calendar", calendar.ACTIONS, lambda: "connected", calendar.FIX)
    return asked


@asynccontextmanager
async def gateway():
    gate = hosted.build_app(hosted.load_settings())
    async with gate.app.router.lifespan_context(gate.app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(gate), base_url="http://127.0.0.1:8200") as http:
            yield http


def headers(token):
    return {"Authorization": f"Bearer {token}"}


async def call(http, token, tool="run_read_action", /, **args):
    """One tool call as one HTTP request, without any greeting before it."""
    r = await http.post("/mcp", headers=headers(token) | {"Accept": "application/json, text/event-stream"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    return json.loads(result["content"][0]["text"]) if result["content"][0]["text"].startswith("{") else result


def rows():
    with sqlite3.connect(os.environ["ONE_MCP_DB"]) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM action_log")]


# ---- the pass ----

def changed(token):
    head, body, signature = token.split(".")
    data = json.loads(base64.urlsafe_b64decode(body + "=="))
    body = base64.urlsafe_b64encode(json.dumps(data | {"repos": ["tea/secret-plans"]}).encode()).decode().rstrip("=")
    return f"{head}.{body}.{signature}"


def now(seconds):
    return int(time.time()) + seconds


BAD = {
    "missing": lambda: {},
    "empty": lambda: {"Authorization": "Bearer "},
    "another kind": lambda: {"Authorization": f"Basic {signed()}"},
    "expired": lambda: headers(signed(iat=now(-200), nbf=now(-200), exp=now(-80))),
    "not valid yet": lambda: headers(signed(nbf=now(60))),
    "made in the future": lambda: headers(signed(iat=now(60))),
    "changed": lambda: headers(changed(signed())),
    "another secret": lambda: headers(signed(key="x" * 40)),
    "no algorithm": lambda: headers(signed(key=None, algorithm="none")),
    "other algorithm": lambda: headers(signed(key=SECRET * 2, algorithm="HS512")),
    "same secret, other algorithm": lambda: headers(signed(algorithm="HS384")),
    "other audience": lambda: headers(signed(aud="collix-web")),
    "several audiences": lambda: headers(signed(aud=["mcp-gateway", "collix-web"])),
    "other issuer": lambda: headers(signed(iss="someone")),
    "a company that is no id": lambda: headers(signed(orgId="tea shop")),
    "too long a lifetime": lambda: headers(signed(exp=now(301))),
    "too long, hidden by a later start": lambda: headers(signed(iat=now(-200), exp=now(120))),
    "expiry that is no number": lambda: headers(signed(exp=float("inf"))),
    "a user that is no id": lambda: headers(signed(userId="a\nb")),
    "repos as text": lambda: headers(signed(repos="tea/web")),
    **{f"without {name}": lambda name=name: headers(signed(without=[name])) for name in claims()},
}


@pytest.mark.parametrize("name", BAD)
async def test_a_request_without_a_valid_pass_is_refused_before_its_body_is_read(name, caplog):
    async def receive():
        raise AssertionError("the body was read")
    sent = []

    async def send(message):
        sent.append(message)
    raw = [(k.lower().encode(), v.encode()) for k, v in BAD[name]().items()]
    gate = hosted.build_app(hosted.load_settings())
    await gate({"type": "http", "method": "POST", "path": "/mcp", "query_string": b"", "headers": [(b"host", b"127.0.0.1:8200"), *raw]}, receive, send)
    assert sent[0]["status"] == 401 and b"valid pass" in sent[1]["body"]
    for _, value in raw:
        assert value.decode().split(" ")[-1] not in caplog.text or value == b"Bearer "


async def test_two_passes_in_one_request_are_refused():
    async with gateway() as http:
        r = await http.post("/mcp", headers=[("Authorization", f"Bearer {signed()}"), ("Authorization", f"Bearer {signed(userId='ravi')}")], json={})
    assert r.status_code == 401


@pytest.mark.parametrize("method,path", [("GET", "/mcp"), ("DELETE", "/mcp"), ("OPTIONS", "/mcp"), ("POST", "/other"), ("GET", "/")])
async def test_every_method_and_address_needs_a_pass(method, path):
    async with gateway() as http:
        assert (await http.request(method, path)).status_code == 401
        assert (await http.request(method, path, headers=headers(signed()))).status_code in (404, 405)


async def test_the_longest_allowed_pass_works():
    async with gateway() as http:
        r = await call(http, signed(exp=now(299)), **LIST)
    assert r["data"][0]["title"] == "An issue of tea/web"


# ---- rights ----

async def test_only_four_tools_and_what_the_pass_allows():
    everything = [*READS, "calendar.list_events", "calendar.create_event", "made.up"]
    async with gateway() as http:
        http.headers.update(headers(signed(actions=everything)))
        async with Client(streamable_http_client(URL, http_client=http)) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert set(tools) == {"find_actions", "run_read_action", "run_server_tool", "list_connections"}
            assert all("ctx" not in t.input_schema["properties"] for t in tools.values())
        found = await call(http, signed(actions=everything), "find_actions", query="list create events issues calendar")
        assert {a["id"] for a in found["actions"]} == set(READS)
        found = await call(http, signed(actions=["github.get_issue"]), "find_actions", query="list issues")
        assert [a["id"] for a in found["actions"]] == ["github.get_issue"]
        assert await call(http, signed(actions=everything), "list_connections") == {"connections": [{"app": "github", "status": "connected"}]}
        assert await call(http, signed(actions=["calendar.list_events"]), "list_connections") == {"connections": []}
        for tool in ("run_write_action", "find_setup"):
            assert (await call(http, signed(actions=everything), tool, action_id="calendar.create_event", input={}))["isError"]


@pytest.mark.parametrize("action", ["github.list_issues", "calendar.list_events", "calendar.create_event"])
async def test_an_action_outside_the_pass_is_refused(action, stand_in):
    async with gateway() as http:
        allowed = ["github.get_issue"] + ([action] if action.startswith("calendar") else [])
        r = await call(http, signed(actions=allowed), action_id=action, input=LIST["input"])
    assert r["error"]["code"] == "UNKNOWN_ACTION" and stand_in == []


@pytest.mark.parametrize("repos,asked", [
    (["tea/web"], "tea/app"),  # in the connection, not in the pass
    (["tea/web", "other/thing"], "other/thing"),  # in the pass, not in the connection
    ([], "tea/web"),
])
async def test_a_repo_must_be_in_the_pass_and_in_the_connection_and_no_other_is_named(repos, asked, stand_in):
    owner, repo = asked.split("/")
    async with gateway() as http:
        r = await call(http, signed(repos=repos), action_id="github.get_issue", input={"owner": owner, "repo": repo, "issue_number": 1})
    assert r["error"]["code"] == "INVALID_INPUT" and stand_in == []
    for other in {"tea/web", "tea/app", "tea/secret-plans", "other/thing"} - {asked}:
        assert other not in r["error"]["message"]


async def test_upper_and_lower_case_do_not_matter_for_a_repo():
    async with gateway() as http:
        assert "data" in await call(http, signed(repos=["Tea/WEB"]), action_id="github.list_issues", input={"owner": "TEA", "repo": "Web"})


async def test_arguments_cannot_change_who_asks_or_what_is_allowed(stand_in):
    claim = {"orgId": "coffee-shop", "groupId": "g2", "userId": "ravi", "repos": ["tea/secret-plans"], "actions": READS, "caller": {"repos": ["tea/secret-plans"]}, "ctx": {}}
    async with gateway() as http:
        r = await call(http, signed(), action_id="github.list_issues", input={"owner": "tea", "repo": "secret-plans"} | claim, **claim)
        assert r["error"]["code"] == "INVALID_INPUT"
        await call(http, signed(), action_id="github.list_issues", input=LIST["input"] | claim, **claim)
    assert stand_in == ["/repos/tea/web/issues"]
    assert {(r["org_id"], r["group_id"], r["user_id"]) for r in rows()} == {("tea-shop", "g1", "asha")}


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_an_issue_that_was_moved_to_another_repo_is_not_followed(monkeypatch, status):
    seen = []

    def moved(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx2.Response(status, headers={"location": "https://api.github.com/repositories/77/issues/5"})
        return httpx2.Response(200, json=issue(5, "tea/secret-plans"))
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(moved))
    async with gateway() as http:
        r = await call(http, signed(), action_id="github.get_issue", input={"owner": "tea", "repo": "web", "issue_number": 1})
    assert r["error"]["code"] == "NOT_FOUND" and len(seen) == 1 and "secret-plans" not in json.dumps(r)


async def test_a_connection_does_not_keep_the_rights_of_an_earlier_pass():
    async with gateway() as http:
        http.headers.update(headers(signed(repos=["tea/web", "tea/app"])))
        async with Client(streamable_http_client(URL, http_client=http)) as c:
            app = {"action_id": "github.list_issues", "input": {"owner": "tea", "repo": "app"}}
            assert not (await c.call_tool("run_read_action", app)).is_error
            http.headers.update(headers(signed(userId="ravi")))
            assert (await c.call_tool("run_read_action", app)).is_error
            assert not (await c.call_tool("run_read_action", LIST)).is_error
    assert [(r["user_id"], r["status"]) for r in rows()] == [("asha", "ok"), ("ravi", "error"), ("ravi", "ok")]


async def test_people_with_different_rights_at_the_same_moment_never_mix(stand_in):
    people = {"asha": ("g1", "web"), "ravi": ("g2", "app"), "zoya": ("g3", "secret-plans")}

    async def one(http, user, repo):
        group, own = people[user]
        r = await call(http, signed(userId=user, groupId=group, repos=[f"tea/{own}"]), action_id="github.list_issues", input={"owner": "tea", "repo": repo})
        if repo == own:
            assert r["data"][0]["title"] == f"An issue of tea/{own}"
        else:
            assert r["error"]["code"] == "INVALID_INPUT"
    async with gateway() as http:
        await asyncio.gather(*(one(http, user, repo) for _ in range(5) for user in people for repo in ("web", "app", "secret-plans")))
    assert len(stand_in) == 15
    log = rows()
    assert len(log) == 45 and all(people[r["user_id"]][0] == r["group_id"] for r in log)
    assert all(sum(r["status"] == "ok" for r in log if r["user_id"] == user) == 5 for user in people)


async def test_a_pass_that_expires_while_the_body_arrives_runs_nothing(monkeypatch, stand_in):
    real = hosted.read_pass
    monkeypatch.setattr(hosted, "read_pass", lambda *a: core.Caller(**(vars(real(*a)) | {"expires": time.time() - 1})))
    async with gateway() as http:
        for tool, args in (("run_read_action", LIST), ("find_actions", {"query": "issues"}), ("list_connections", {})):
            assert (await call(http, signed(), tool, **args))["error"]["code"] == "PASS_EXPIRED"
    assert stand_in == []


# ---- limits and log ----

async def test_the_limit_counts_for_each_company_and_user():
    async with gateway() as http:
        for n in range(30):
            assert "data" in await call(http, signed(groupId=f"g{n}"), **LIST)
        assert (await call(http, signed(groupId="another"), **LIST))["error"]["code"] == "RATE_LIMITED"
        assert "data" in await call(http, signed(userId="ravi"), **LIST)


async def test_the_limit_uses_limited_memory_and_nobody_gets_a_fresh_one(monkeypatch):
    def someone(name):
        return core.Caller("tea-shop", "g1", name, frozenset(READS), frozenset(), 0)
    clock = [1000.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(core, "MAX_CALLERS", 3)
    for _ in range(30):
        core._count_call(someone("a"))
    clock[0] += 30
    for name in "bc":
        core._count_call(someone(name))
    for name in ("d", "a"):  # no room for a new person, and the limit of the first still counts
        with pytest.raises(GatewayError) as e:
            core._count_call(someone(name))
        assert e.value.code == "RATE_LIMITED"
    core._count_call(someone("b"))
    clock[0] += 31  # a has been idle for a minute and makes room
    core._count_call(someone("d"))
    assert [key[1] for key in core._calls] == ["c", "b", "d"]


async def test_the_log_names_the_people_but_no_content(caplog, capfd):
    token = signed()
    async with gateway() as http:
        await call(http, token, **LIST)
        await call(http, token, action_id="github.get_issue", input={"owner": "tea", "repo": "PRIVATE-WORDS", "issue_number": 1})
        await call(http, token, action_id="PRIVATE-WORDS", input={})
        await call(http, token, "find_actions", query="PRIVATE-WORDS")
        await call(http, token, "run_read_action", action_id=["PRIVATE-WORDS"], input="PRIVATE-WORDS")
    assert [(r["org_id"], r["group_id"], r["user_id"], r["action_id"], r["error_code"]) for r in rows()] == [
        ("tea-shop", "g1", "asha", "github.list_issues", None), ("tea-shop", "g1", "asha", "github.get_issue", "INVALID_INPUT"), ("tea-shop", "g1", "asha", None, "UNKNOWN_ACTION")]
    out = capfd.readouterr()
    written = json.dumps(rows()) + "".join(r.getMessage() for r in caplog.records if r.levelname != "INFO" and r.levelname != "DEBUG") + out.out + out.err
    for private in ("PRIVATE-WORDS", token, token.split(".")[2], "ghp_FAKE", SECRET, "An issue of"):
        assert private not in written


async def test_an_old_log_file_still_works(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_FAKE")
    monkeypatch.setenv("GITHUB_REPOS", "tea/web")
    with sqlite3.connect(os.environ["ONE_MCP_DB"]) as db:
        db.execute("CREATE TABLE action_log (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, tool TEXT NOT NULL, action_id TEXT, status TEXT NOT NULL, error_code TEXT, duration_ms INTEGER NOT NULL)")
        db.execute("INSERT INTO action_log (created_at, tool, status, duration_ms) VALUES ('2026-12-01', 'run_read_action', 'ok', 5)")
    await core.run_action("read", "github.list_issues", LIST["input"])  # local mode
    async with gateway() as http:
        await call(http, signed(), **LIST)
    assert [(r["created_at"][:4], r["user_id"]) for r in rows()][0] == ("2026", None)
    assert [r["user_id"] for r in rows()] == [None, None, "asha"]


# ---- the HTTP server ----

@pytest.mark.parametrize("host,status", [("127.0.0.1:8200", 200), ("localhost:8200", 200), ("evil.example", 421), ("127.0.0.1:9999", 421)])
async def test_the_host_header_is_checked(host, status):
    async with gateway() as http:
        r = await http.post("/mcp", headers=headers(signed()) | {"Host": host, "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == status


async def test_web_pages_and_large_requests_are_refused():
    async with gateway() as http:
        common = headers(signed()) | {"Accept": "application/json, text/event-stream"}
        r = await http.post("/mcp", headers=common | {"Origin": "http://127.0.0.1:8200"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 403
        r = await http.post("/mcp", headers=common | {"Content-Type": "application/json"}, content=b" " * (hosted.MAX_BODY + 1))
        assert r.status_code == 413

        async def in_parts():  # without a stated length
            for _ in range(70):
                yield b" " * 1024
        r = await http.post("/mcp", headers=common | {"Content-Type": "application/json"}, content=in_parts())
        assert r.status_code == 413


# ---- starting ----

@pytest.mark.parametrize("name,value", [
    ("GATEWAY_PASS_SECRET", None), ("GATEWAY_PASS_SECRET", "x" * 31), ("GATEWAY_PASS_SECRET", " " * 40), ("JWT_SECRET", SECRET),
    ("GATEWAY_DATA_KEY", None), ("GATEWAY_DATA_KEY", "ab" * 32), ("GATEWAY_DATA_KEY", "00112233445566778899aabbccddeef" * 2), ("GATEWAY_DATA_KEY", "a good long sentence is not a key, whatever its length may be!!"),
    ("GATEWAY_DATA_KEY_OLD", "short"), ("GATEWAY_DATA_KEY_OLD", ENV["GATEWAY_DATA_KEY"].upper()),
    ("GATEWAY_PORT", "0"), ("GATEWAY_PORT", "http"),
])
def test_it_does_not_start_with_a_missing_or_wrong_setting(monkeypatch, name, value):
    monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as e:
        hosted.load_settings()
    assert ("GATEWAY_PASS_SECRET" if name == "JWT_SECRET" else name) in str(e.value) and SECRET not in str(e.value)
    assert not value or len(value) < 8 or value not in str(e.value)


@pytest.mark.parametrize("name", ["GATEWAY_PASS_SECRET", "JWT_SECRET", "GITHUB_TOKEN"])
def test_the_data_key_must_differ_from_every_other_secret(monkeypatch, name):
    monkeypatch.setenv(name, ENV["GATEWAY_DATA_KEY"])
    with pytest.raises(SystemExit, match="GATEWAY_DATA_KEY must not be the same") as e:
        hosted.load_settings()
    assert ENV["GATEWAY_DATA_KEY"] not in str(e.value)


def test_it_listens_on_this_computer_only_unless_configured(monkeypatch):
    s = hosted.load_settings()
    assert (s.host, s.port, s.allowed_hosts) == ("127.0.0.1", 8200, ["127.0.0.1:8200", "localhost:8200"]) and SECRET not in repr(s) and "keys" not in repr(s)
    monkeypatch.setenv("GATEWAY_HOST", "10.0.0.5")
    monkeypatch.setenv("GATEWAY_ALLOWED_HOSTS", "gateway:8200, 10.0.0.5:8200")
    s = hosted.load_settings()
    assert (s.host, s.allowed_hosts) == ("10.0.0.5", ["gateway:8200", "10.0.0.5:8200"])


async def test_the_real_program_starts_answers_and_writes_no_secret(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "ONE_MCP_DB": str(tmp_path / "real.db"), "ONE_MCP_HOME": str(tmp_path / "home")}
    refused = subprocess.run([sys.executable, "hosted.py"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
    assert refused.returncode == 1 and all(name in refused.stderr for name in ("GATEWAY_PASS_SECRET", "GATEWAY_DATA_KEY"))

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = signed(repos=["tea/app"])
    with (tmp_path / "out").open("w+") as out:
        # Without a connection nothing can leave this computer, although the token of local mode is set.
        program = subprocess.Popen([sys.executable, "hosted.py"], cwd=ROOT, env=env | ENV | {"GITHUB_REPOS": "tea/app", "GATEWAY_PORT": str(port)}, stdout=out, stderr=out)
        try:
            async with httpx2.AsyncClient(headers=headers(token)) as http:
                for _ in range(150):
                    try:
                        await http.get(f"http://127.0.0.1:{port}/mcp")
                        break
                    except httpx2.TransportError:
                        await asyncio.sleep(0.1)
                async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as c:
                    assert len((await c.list_tools()).tools) == 4
                    r = await c.call_tool("run_read_action", {"action_id": "github.list_issues", "input": {"owner": "tea", "repo": "app"}})
                    assert json.loads(r.content[0].text)["error"]["code"] == "NOT_CONNECTED"
                assert (await http.post(f"http://127.0.0.1:{port}/mcp", headers=headers("wrong-" + token))).status_code == 401
        finally:
            program.terminate()
            program.wait(10)
        out.seek(0)
        written = out.read()
    assert token not in written and SECRET not in written and ENV["GATEWAY_DATA_KEY"] not in written and "Pass refused" in written
    assert "INFO" not in written  # at that level the HTTP library writes the address of each GitHub request
