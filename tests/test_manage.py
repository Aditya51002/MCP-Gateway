"""Managing connections over HTTP, with two made-up companies, made-up tokens and a stand-in for GitHub."""
import asyncio
import json
import sqlite3
import time
from collections import Counter

import httpx2
import jwt
import pytest

import connections
import core
import hosted
import manage
from connectors import github
from test_connections import KEY, REPOS, TOKENS, ask, caller, database, files, github_of_two, store  # noqa: F401
from test_hosted import LIST, SECRET, call, gateway, headers, issue, signed

pytestmark = pytest.mark.anyio
PATH = "/connections/github"
ROUTES = {"status": ("GET", PATH), "connect": ("PUT", PATH), "repos": ("PATCH", PATH), "disconnect": ("DELETE", PATH), "test": ("POST", PATH + "/test")}
NEW = "ghp_NEW0TOKEN0MADE0UP"


@pytest.fixture(autouse=True)
def no_earlier_tests():
    manage._tests.clear()


def admin_pass(action="status", org="tea-shop", key=SECRET, without=(), **changes):
    now = int(time.time())
    claims = {"iss": "collix-backend", "aud": "mcp-gateway-connections", "iat": now, "nbf": now, "exp": now + 60, "orgId": org, "action": action} | changes
    return jwt.encode({k: v for k, v in claims.items() if k not in without}, key, "HS256")


async def send(http, action, org="tea-shop", signed_pass=None, **body):
    method, path = ROUTES[action]
    return await http.request(method, path, headers=headers(signed_pass or admin_pass(action, org)), json=body or None)


async def version(http, org="tea-shop"):
    return (await send(http, "status", org)).json()["version"]


# ---- the pass ----

@pytest.mark.parametrize("action", ROUTES)
async def test_a_question_pass_does_not_work_on_any_route(action):
    question = signed(orgId="tea-shop", action=action)
    before = database("SELECT * FROM connections")
    async with gateway() as http:
        assert (await send(http, action, signed_pass=question, repos=["tea/web"], version=None, token=NEW)).status_code == 401
    assert database("SELECT * FROM connections") == before


@pytest.mark.parametrize("action", [*ROUTES, "github.list_issues"])
async def test_a_pass_for_connections_never_reads_from_an_app(action, github_of_two):
    extra = {"groupId": "g1", "userId": "asha", "actions": ["github.list_issues"], "repos": ["tea/web"]}
    async with gateway() as http:
        r = await http.post("/mcp", headers=headers(admin_pass(action, **extra)) | {"Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "run_read_action", "arguments": LIST}})
        assert r.status_code == 401
    assert github_of_two == []


async def test_a_pass_works_for_its_own_action_only():
    async with gateway() as http:
        for action in ROUTES:
            for other in ROUTES:
                if other != action:
                    assert (await send(http, action, signed_pass=admin_pass(other))).status_code == 401, (action, other)
        for path in ("/connections", "/connections/slack", PATH + "/", PATH + "/other"):
            assert (await http.get(path, headers=headers(admin_pass()))).status_code == 401
    assert len(store().rows()) == 2


def at(seconds):
    return int(time.time()) + seconds


@pytest.mark.parametrize("wrong", [
    lambda: {"exp": at(61)}, lambda: {"iat": at(-30), "exp": at(40)}, lambda: {"iat": at(-200), "nbf": at(-200), "exp": at(-145)}, lambda: {"nbf": at(60), "exp": at(100)},
    lambda: {"aud": "mcp-gateway"}, lambda: {"aud": ["mcp-gateway-connections"]}, lambda: {"iss": "someone"}, lambda: {"orgId": "tea shop"}, lambda: {"orgId": ["tea-shop"]},
    lambda: {"action": ["status"]}, lambda: {"key": "x" * 40}, *({"without": [name]}.copy for name in ("iss", "aud", "iat", "nbf", "exp", "orgId", "action")),
])
async def test_a_wrong_pass_is_refused_before_the_body_is_read(wrong):
    async def receive():
        raise AssertionError("the body was read")
    sent = []

    async def keep(message):
        sent.append(message)
    gate = hosted.build_app(hosted.load_settings())
    await gate({"type": "http", "method": "GET", "path": PATH, "query_string": b"", "headers": [(b"authorization", f"Bearer {admin_pass(**wrong())}".encode())]}, receive, keep)
    assert sent[0]["status"] == 401 and b"valid pass" in sent[1]["body"]


async def test_a_pass_that_expires_while_the_body_is_sent_changes_nothing(monkeypatch):
    token, later = admin_pass("connect"), time.time() + 90
    async with gateway() as http:
        seen = await version(http)

        async def slow():
            monkeypatch.setattr(manage.time, "time", lambda: later)
            yield json.dumps({"repos": ["tea/web"], "version": seen, "token": NEW}).encode()
        r = await http.put(PATH, headers=headers(token), content=slow())
    assert r.status_code == 401 and r.json()["error"]["code"] == "PASS_EXPIRED"
    assert store().connection("tea-shop", "github").token == TOKENS["tea-shop"]


# ---- the routes ----

async def test_connect_change_repos_and_disconnect_touch_only_the_company_of_the_pass():
    async with gateway() as http:
        other = store().connection("coffee-shop", "github")
        none = (await send(http, "status", "book-shop")).json()
        assert none == {"status": "not_connected", "repos": [], "updatedAt": None, "version": None}

        assert (await send(http, "connect", "book-shop", repos=["book/web"], version=None)).status_code == 400  # without a token
        made = (await send(http, "connect", "book-shop", repos=["Book/Web", "book/app", "book/web"], version=None, token=NEW, orgId="coffee-shop")).json()
        assert made["status"] == "connected" and made["repos"] == ["book/app", "book/web"] and made["previous"] == []
        assert store().connection("book-shop", "github") == core.Connection(NEW, frozenset(["book/app", "book/web"]))

        less = (await send(http, "repos", "book-shop", repos=["book/app"], version=made["version"])).json()
        assert (less["repos"], less["previous"]) == (["book/app"], ["book/app", "book/web"])
        assert store().connection("book-shop", "github") == core.Connection(NEW, frozenset(["book/app"]))

        gone = (await send(http, "disconnect", "book-shop")).json()
        assert gone == none | {"removed": True, "previous": ["book/app"]}
        assert (await send(http, "disconnect", "book-shop")).json() == none | {"removed": False, "previous": []}
        assert (await send(http, "test", "book-shop")).status_code == 404
        assert (await send(http, "repos", "book-shop", repos=["book/app"], version=None)).status_code == 404
        assert store().connection("coffee-shop", "github") == other


async def test_a_token_sent_with_a_change_of_repos_is_not_used():
    async with gateway() as http:
        r = await send(http, "repos", repos=["tea/web"], version=await version(http), token=NEW)
    assert r.status_code == 200 and store().connection("tea-shop", "github") == core.Connection(TOKENS["tea-shop"], frozenset(["tea/web"]))


async def test_lookups_stop_at_once_for_a_repo_taken_off_the_list(github_of_two):
    async with gateway() as http:
        assert "data" in await ask(http, "tea-shop", "tea/web")
        await send(http, "repos", repos=["shared/site"], version=await version(http))
        assert (await ask(http, "tea-shop", "tea/web"))["error"]["code"] == "INVALID_INPUT"
        await send(http, "disconnect")
        assert (await ask(http, "tea-shop", "shared/site"))["error"]["code"] == "NOT_CONNECTED"
        assert "data" in await ask(http, "coffee-shop", "shared/site")
    assert len(github_of_two) == 2


async def test_of_two_admins_who_change_it_at_the_same_time_one_is_told():
    async with gateway() as http:
        seen = await version(http)
        wanted = [["tea/web", f"tea/n{n}"] for n in range(8)]
        replies = await asyncio.gather(*(send(http, "repos", repos=repos, version=seen) for repos in wanted))
        assert Counter(r.status_code for r in replies) == {200: 1, 409: 7}
        (won,) = [r.json() for r in replies if r.status_code == 200]
        assert store().status("tea-shop", "github")["repos"] == won["repos"]
        replies = await asyncio.gather(*(send(http, "connect", "book-shop", repos=["tea/web"], version=None, token=NEW) for _ in range(4)))
        assert Counter(r.status_code for r in replies) == {200: 1, 409: 3}
        # A stale page must not bring a connection back.
        seen = await version(http)
        await send(http, "disconnect")
        for action in ("connect", "repos"):
            r = await send(http, action, repos=["tea/web"], version=seen, token=NEW)
            assert (r.status_code, r.json()["error"]["code"]) == (409, "CHANGED")
    assert store().connection("tea-shop", "github") is None


@pytest.mark.parametrize("wrong", [
    {"version": 1}, {"repos": None}, {"repos": []}, {"token": None}, {"repos": ["tea/web", "web"]}, {"repos": ["tea/.."]}, {"repos": ["tea/web\n"]}, {"repos": "tea/web"}, {"repos": [1]},
    {"repos": [f"tea/r{n}" for n in range(51)]}, {"token": "ghp_TYPO 0HERE"}, {"token": "short"},
    {"token": "x" * 256}, {"token": ["ghp_TYPO0HERE"]}, {"filler": "ghp_TYPO0HERE" * 2000},
])
async def test_wrong_input_changes_nothing_and_is_not_repeated(wrong, caplog):
    async with gateway() as http:
        r = await send(http, "connect", **{"repos": ["tea/web"], "token": "ghp_TYPO0HERE", "version": await version(http)} | wrong)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_INPUT" and "TYPO" not in r.text + caplog.text
    assert store().connection("tea-shop", "github") == core.Connection(TOKENS["tea-shop"], frozenset(REPOS["tea-shop"]))


async def test_a_body_that_never_ends_is_given_up(monkeypatch):
    monkeypatch.setattr(manage, "BODY_SECONDS", 0.05)

    async def drip():
        yield b'{"repos"'
        await asyncio.sleep(5)
    async with gateway() as http:
        started = time.monotonic()
        assert (await http.put(PATH, headers=headers(admin_pass("connect")), content=drip())).status_code == 400
        assert time.monotonic() - started < 2


async def test_a_record_that_cannot_be_read_says_so_and_can_be_replaced_or_removed():
    database("UPDATE connections SET token = x'00ff', repos = x'00ff'")
    async with gateway() as http:
        for org in TOKENS:
            seen = (await send(http, "status", org)).json()
            assert seen["status"] == "unreadable" and seen["repos"] == [] and seen["version"]
            assert (await send(http, "repos", org, repos=["tea/web"], version=seen["version"])).status_code == 404
        r = await send(http, "connect", repos=["tea/web"], version=await version(http), token=NEW)
        assert r.json()["status"] == "connected"
        assert (await send(http, "disconnect", "coffee-shop")).json()["removed"] is True


# ---- the test ----

async def test_a_test_reads_once_for_each_repo_and_tells_the_reasons_apart(monkeypatch):
    replies = {"tea/web": 200, "tea/gone": 404, "tea/refused": 403, "tea/moved": 301, "tea/noissues": 410, "tea/down": 502, "tea/busy": 429, "tea/lost": None, "tea/expired": 401}
    store().add("tea-shop", "github", TOKENS["tea-shop"], list(replies))
    asked = []

    def answer(request):
        repo = "/".join(request.url.path.split("/")[2:4])
        asked.append((repo, request.method, request.url.params["per_page"]))
        if replies[repo] is None:
            raise httpx2.ConnectError("no way " + request.headers["authorization"])
        return httpx2.Response(replies[repo], json=[issue(1, repo)], headers={"location": "https://elsewhere.test/"})
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    async with gateway() as http:
        r = (await send(http, "test")).json()
    assert {x["repo"]: x["result"] for x in r["results"]} == {
        "tea/web": "works", "tea/gone": "no_access", "tea/refused": "no_access", "tea/moved": "no_access", "tea/noissues": "no_access",
        "tea/down": "unreachable", "tea/busy": "unreachable", "tea/lost": "unreachable", "tea/expired": "token_refused"}
    assert sorted(asked) == sorted((repo, "GET", "1") for repo in replies) and set(r) == {"results"}


async def test_a_github_that_hangs_ends_the_test_in_time(monkeypatch):
    monkeypatch.setattr(manage, "TEST_SECONDS", 0.1)
    store().add("tea-shop", "github", TOKENS["tea-shop"], ["tea/web", *(f"tea/n{n}" for n in range(30))])

    async def answer(request):
        if "/tea/web/" not in request.url.path:
            await asyncio.sleep(30)
        return httpx2.Response(200, json=[])
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    async with gateway() as http:
        started = time.monotonic()
        results = {x["repo"]: x["result"] for x in (await send(http, "test")).json()["results"]}
        assert time.monotonic() - started < 3
    assert len(results) == 31 and results["tea/n1"] == "unreachable"


async def test_tests_are_limited_for_each_company():
    async with gateway() as http:
        assert [(await send(http, "test")).status_code for _ in range(6)] == [200] * 5 + [429]
        assert (await send(http, "test", "coffee-shop")).status_code == 200
        assert (await send(http, "status")).status_code == 200


async def test_a_connection_replaced_during_a_test_gives_no_result(monkeypatch):
    def answer(request):
        store().add("tea-shop", "github", NEW, ["tea/web"])
        return httpx2.Response(200, json=[])
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    async with gateway() as http:
        assert (await send(http, "test")).status_code == 409


# ---- nothing leaks ----

async def test_no_token_in_any_reply_log_or_file(monkeypatch, caplog, capfd):
    caplog.set_level("DEBUG")
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(lambda request: httpx2.Response(403, json={"message": request.headers["authorization"]})))
    real, replies = connections.Store._write, []

    def broken(*args):
        raise error(f"the token is {args[4]}")
    async with gateway() as http:
        seen = await version(http)
        for error in (RuntimeError, sqlite3.OperationalError):
            monkeypatch.setattr(connections.Store, "_write", broken)
            replies.append(await send(http, "connect", repos=["tea/web"], version=seen, token=NEW))
            assert replies[-1].status_code == 500
        monkeypatch.setattr(connections.Store, "_write", real)
        replies.append(await send(http, "connect", repos=["tea/web"], version=seen, token=NEW))
        assert replies[-1].status_code == 200
        for action in ("status", "test", "disconnect"):
            replies.append(await send(http, action))
    out = capfd.readouterr()
    shown = "\n".join([*(r.text + str(r.headers) for r in replies), caplog.text, out.out, out.err]).encode() + files()
    for private in (NEW, "NEW0TOKEN", TOKENS["tea-shop"], KEY, SECRET):
        assert private.encode() not in shown


async def test_the_local_command_and_the_routes_work_on_the_same_connections():
    async with gateway() as http:
        store().add("tea-shop", "github", NEW, ["tea/app"])  # what the command calls
        assert (await send(http, "status")).json()["repos"] == ["tea/app"]
        assert (await call(http, signed(), "list_connections"))["connections"][0]["status"] == "connected"
    assert store().load(caller("tea-shop", ["tea/app"]), "github").token == NEW
