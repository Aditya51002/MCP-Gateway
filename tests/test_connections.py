"""Connections of two made-up companies, with two made-up tokens and a stand-in for GitHub."""
import asyncio
import json
import os
import pty
import random
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from collections import Counter

import httpx2
import pytest

import connections
import core
import hosted
from connections import Store, read_keys
from connectors import github
from test_hosted import LIST, READS, ROOT, SECRET, call, gateway, issue, rows, signed

pytestmark = pytest.mark.anyio
KEY, NEXT_KEY = "0f1e2d3c4b5a69788796a5b4c3d2e1f0" * 2, "1032547698badcfeefcdab8967452301" * 2
TOKENS = {"tea-shop": "ghp_TEA0TOKEN0MADE0UP", "coffee-shop": "ghp_COFFEE0TOKEN0MADE0UP"}
OWNER = {token: company for company, token in TOKENS.items()}
REPOS = {"tea-shop": ["tea/web", "shared/site"], "coffee-shop": ["coffee/web", "shared/site"]}


def use_keys(monkeypatch, key, old=None):
    monkeypatch.setenv("GATEWAY_DATA_KEY", key)
    monkeypatch.setenv("GATEWAY_DATA_KEY_OLD", old or "")


def store():
    keys, problems = read_keys()
    assert not problems
    return Store(connections.store_path(), keys)


def database(sql, *args):
    with sqlite3.connect(connections.store_path()) as db:
        return db.execute(sql, args).fetchall()


def files():
    """All bytes of the database and whatever lies beside it."""
    return b"".join(f.read_bytes() for f in connections.store_path().parent.iterdir() if f.is_file())


def caller(company, repos=None):
    return core.Caller(company, "g1", "asha", frozenset(READS), frozenset(repos or REPOS[company]), time.time() + 60)


def ask(http, company, repo, user="asha", repos=None, **extra):
    owner, name = repo.split("/")
    return call(http, signed(orgId=company, userId=user, repos=repos or [repo]), action_id="github.list_issues", input={"owner": owner, "repo": name} | extra)


@pytest.fixture(autouse=True)
def github_of_two(monkeypatch):
    """Says whose token came with each request, and answers slowly enough for them to overlap."""
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("GATEWAY_DB", raising=False)
    monkeypatch.setenv("GATEWAY_PASS_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_LOCAL_ONLY")  # a trap: hosted mode must never use these two
    monkeypatch.setenv("GITHUB_REPOS", "tea/web,coffee/web,shared/site")
    use_keys(monkeypatch, KEY)
    for company, token in TOKENS.items():
        store().add(company, "github", token, REPOS[company])
    seen = []

    async def answer(request):
        owner = OWNER[request.headers["authorization"].removeprefix("Bearer ")]
        repo = "/".join(request.url.path.split("/")[2:4])
        seen.append((owner, repo))
        await asyncio.sleep(random.random() / 50)
        return httpx2.Response(200, json=[issue(1, f"{repo} for {owner}")])
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    core.register("github", github.ACTIONS, github.status, github.FIX)
    return seen


# ---- each company with its own token ----

async def test_many_mixed_requests_at_once_each_use_the_token_of_their_company(github_of_two):
    async def one(http, company, repo, n):
        r = await ask(http, company, repo, user=f"u{n}")
        assert r["data"][0]["title"] == f"An issue of {repo} for {company}"
    wanted = [(company, repo, n) for n in range(25) for company in TOKENS for repo in REPOS[company]]  # the same users and a shared repo in both
    random.shuffle(wanted)
    async with gateway() as http:
        await asyncio.gather(*(one(http, *w) for w in wanted))
    assert Counter(github_of_two) == Counter((company, repo) for company, repo, _ in wanted)
    assert Counter(r["org_id"] for r in rows()) == {"tea-shop": 50, "coffee-shop": 50}


@pytest.mark.parametrize("company,other", [("tea-shop", "coffee/web"), ("coffee-shop", "tea/web")])
async def test_the_repo_of_the_other_company_is_refused_even_if_the_pass_names_it(company, other, github_of_two):
    async with gateway() as http:
        for extra in ({}, {"orgId": "tea-shop", "org_id": "coffee-shop", "token": "x", "connection": {"token": "x", "repos": [other]}}):
            r = await ask(http, company, other, **extra)
            assert r["error"]["code"] == "INVALID_INPUT" and "shared/site" not in r["error"]["message"]
    assert github_of_two == []


async def test_without_a_connection_the_settings_of_local_mode_are_never_used(github_of_two):
    async with gateway() as http:
        r = await ask(http, "book-shop", "tea/web")
        assert r["error"]["code"] == "NOT_CONNECTED" and "GITHUB_TOKEN" not in r["error"]["message"]
        status = await call(http, signed(orgId="book-shop"), "list_connections")
        assert status["connections"][0]["status"] == "not_connected" and "GITHUB_TOKEN" not in json.dumps(status)
        assert (await call(http, signed(), "list_connections"))["connections"] == [{"app": "github", "status": "connected"}]
    with pytest.raises(core.GatewayError, match="not connected"):  # also if the way to load a connection were forgotten
        await core.run_action("read", "github.list_issues", LIST["input"], caller("tea-shop"))
    assert github_of_two == []


async def test_a_refused_token_gives_no_advice_about_local_settings(monkeypatch):
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(lambda _: httpx2.Response(401, json={"message": TOKENS["tea-shop"]})))
    async with gateway() as http:
        r = await ask(http, "tea-shop", "tea/web")
    assert r["error"]["code"] == "NOT_CONNECTED" and "GITHUB_TOKEN" not in json.dumps(r) and "ghp_" not in json.dumps(r)


# ---- disconnect ----

async def test_one_company_disconnects_while_the_other_is_working(github_of_two):
    async with gateway() as http:
        async def work():
            return [await ask(http, "coffee-shop", "coffee/web", user=f"u{n % 3}") for n in range(20)]
        running = asyncio.create_task(work())
        await asyncio.sleep(0.05)
        assert "data" in await ask(http, "tea-shop", "tea/web")
        store().remove("tea-shop", "github")
        before = github_of_two.count(("tea-shop", "tea/web"))
        assert (await ask(http, "tea-shop", "tea/web"))["error"]["code"] == "NOT_CONNECTED"  # without a restart
        assert all("data" in r for r in await running)
    assert github_of_two.count(("tea-shop", "tea/web")) == before


@pytest.mark.parametrize("change", ["disconnect", "other token", "fewer repos"])
async def test_a_connection_that_changes_during_a_request_gives_no_data(monkeypatch, change):
    def answer(request):
        if change == "disconnect":
            store().remove("tea-shop")
        else:
            store().add("tea-shop", "github", *(("ghp_ANOTHER0ONE", REPOS["tea-shop"]) if change == "other token" else (TOKENS["tea-shop"], ["shared/site"])))
        return httpx2.Response(200, json=[issue(1, "tea/web")])
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    async with gateway() as http:
        r = await ask(http, "tea-shop", "tea/web")
        assert r["error"]["code"] == "NOT_CONNECTED" and "An issue" not in json.dumps(r)


async def test_a_second_try_loads_the_connection_again(monkeypatch):
    used = []

    def answer(request):
        used.append(request.headers["authorization"])
        store().remove("tea-shop")
        return httpx2.Response(502)
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    async with gateway() as http:
        assert (await ask(http, "tea-shop", "tea/web"))["error"]["code"] == "NOT_CONNECTED"
    assert len(used) == 1


@pytest.mark.parametrize("remove", [lambda: store().remove("tea-shop", "github"), lambda: store().remove("tea-shop"),
                                    lambda: store().add("tea-shop", "github", "ghp_ANOTHER0ONE", ["tea/web"])])
def test_a_removed_or_replaced_token_is_gone_from_the_files(remove):
    for n in range(40):  # more than one page of the database
        store().add(f"company-{n}", "github", "ghp_" + "A" * 200, ["a/b"])
    ((sealed,),) = database("SELECT token FROM connections WHERE org_id = 'tea-shop'")
    assert sealed in files()
    remove()
    left = files()
    assert sealed not in left and sealed[:16] not in left and sealed[-16:] not in left
    assert [f.name for f in connections.store_path().parent.iterdir() if f.name.startswith("connections")] == ["connections.db"]
    assert store().load(caller("coffee-shop"), "github").token == TOKENS["coffee-shop"]


# ---- the records ----

COPY = "UPDATE connections SET (key_id, token, repos) = (SELECT key_id, token, repos FROM connections WHERE org_id = 'coffee-shop') WHERE org_id = 'tea-shop'"


@pytest.mark.parametrize("change", [
    COPY,
    COPY.replace("(key_id, token, repos)", "(token)").replace("SELECT key_id, token, repos", "SELECT token"),
    "UPDATE connections SET repos = '[\"coffee/web\", \"tea/web\"]' WHERE org_id = 'tea-shop'",
    "UPDATE connections SET token = substr(token, 1, 20) || x'00' || substr(token, 22) WHERE org_id = 'tea-shop'",
    "UPDATE connections SET token = x'' WHERE org_id = 'tea-shop'",
    "UPDATE connections SET token = 'ghp_PLAIN0TEXT' WHERE org_id = 'tea-shop'",
    "UPDATE connections SET repos = x'00ff' WHERE org_id = 'tea-shop'",
    "UPDATE connections SET key_id = 'another' WHERE org_id = 'tea-shop'",
])
async def test_a_copied_or_changed_record_cannot_be_used(change, github_of_two, caplog):
    database(change)
    async with gateway() as http:
        assert (await ask(http, "tea-shop", "tea/web", repos=["tea/web", "coffee/web"]))["error"]["code"] == "NOT_CONNECTED"
        assert "data" in await ask(http, "coffee-shop", "coffee/web")
    assert [company for company, _ in github_of_two] == ["coffee-shop"]
    assert "connection of company tea-shop cannot be read" in caplog.text and "ghp_" not in caplog.text


def test_a_record_moved_to_another_app_does_not_open():
    database("UPDATE connections SET app = 'slack' WHERE org_id = 'tea-shop'")
    assert store().load(caller("tea-shop"), "slack") is None


def test_the_same_token_is_never_stored_the_same_way_twice():
    store().add("coffee-shop", "github", TOKENS["tea-shop"], REPOS["tea-shop"])
    first = database("SELECT token FROM connections")
    store().add("coffee-shop", "github", TOKENS["tea-shop"], REPOS["tea-shop"])
    assert len({sealed for sealed, in first + database("SELECT token FROM connections")}) == 3


async def test_a_database_that_is_gone_or_locked_is_an_error_without_details(monkeypatch):
    async with gateway() as http:
        connections.store_path().unlink()
        for tool, args in (("run_read_action", LIST), ("list_connections", {})):
            r = await call(http, signed(), tool, **args)
            assert r["error"]["code"] == "APP_ERROR" and "database" not in json.dumps(r) and str(connections.store_path()) not in json.dumps(r)


@pytest.mark.skipif(os.name == "nt", reason="no such modes")
def test_only_the_owner_can_read_the_file():
    assert stat.S_IMODE(connections.store_path().stat().st_mode) == 0o600


# ---- the key ----

async def test_with_a_wrong_key_nothing_opens(monkeypatch, github_of_two):
    use_keys(monkeypatch, NEXT_KEY)
    async with gateway() as http:
        for company in TOKENS:
            assert (await ask(http, company, "shared/site"))["error"]["code"] == "NOT_CONNECTED"
    assert github_of_two == []


async def test_old_and_new_key_work_side_by_side_and_the_old_one_is_not_needed_afterwards(monkeypatch):
    sealed = [s for s, in database("SELECT token FROM connections")]
    use_keys(monkeypatch, NEXT_KEY, KEY)
    store().add("book-shop", "github", "ghp_BOOK0TOKEN", ["book/web"])
    assert [store().load(caller(c), "github").token for c in TOKENS] == list(TOKENS.values())
    assert store().change_key() == (2, 0) and store().change_key() == (0, 0)
    assert not any(s in files() for s in sealed)
    use_keys(monkeypatch, NEXT_KEY)
    assert [store().load(caller(c), "github") for c in TOKENS] == [core.Connection(TOKENS[c], frozenset(REPOS[c])) for c in TOKENS]
    assert store().load(caller("book-shop", ["book/web"]), "github").token == "ghp_BOOK0TOKEN"
    use_keys(monkeypatch, KEY)
    assert store().load(caller("tea-shop"), "github") is None


def test_a_key_change_that_stops_halfway_loses_nothing(monkeypatch):
    use_keys(monkeypatch, NEXT_KEY, KEY)
    real, done = Store._seal, []

    def stops(self, *args):
        if done:
            raise KeyboardInterrupt
        done.append(1)
        return real(self, *args)
    monkeypatch.setattr(Store, "_seal", stops)
    with pytest.raises(KeyboardInterrupt):
        store().change_key()
    monkeypatch.setattr(Store, "_seal", real)
    assert len({key for key, in database("SELECT key_id FROM connections")}) == 2
    assert all(store().load(caller(c), "github").token == TOKENS[c] for c in TOKENS)
    assert store().change_key() == (1, 0)


def test_a_key_change_killed_by_the_system_loses_nothing(monkeypatch):
    for n in range(150):
        store().add(f"company-{n}", "github", f"ghp_NUMBER{n}", ["a/b"])
    use_keys(monkeypatch, NEXT_KEY, KEY)
    command = subprocess.Popen([sys.executable, "connections.py", "change-key"], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (old,) = {row[2] for row in store().rows()} - {next(iter(read_keys()[0]))}
    for _ in range(20_000):
        left = sum(row[2] == old for row in store().rows())
        if left < 145:
            break
        time.sleep(0.001)
    command.send_signal(signal.SIGKILL)
    command.wait()
    left = sum(row[2] == old for row in store().rows())
    assert 0 < left < 152
    assert all(store().load(caller(f"company-{n}", ["a/b"]), "github").token == f"ghp_NUMBER{n}" for n in range(150))
    assert store().change_key() == (left, 0)


def test_a_connection_removed_or_replaced_during_a_key_change_is_left_alone(monkeypatch):
    use_keys(monkeypatch, NEXT_KEY, KEY)
    real = Store._open

    def meanwhile(self, org_id, *args):
        token = real(self, org_id, *args)
        if org_id == "tea-shop":
            self.remove("tea-shop")
        else:
            self.add("coffee-shop", "github", "ghp_NEW0TOKEN", ["coffee/web"])
        return token
    monkeypatch.setattr(Store, "_open", meanwhile)
    assert store().change_key() == (0, 0)
    monkeypatch.setattr(Store, "_open", real)
    assert store().load(caller("tea-shop"), "github") is None and store().load(caller("coffee-shop"), "github").token == "ghp_NEW0TOKEN"


@pytest.mark.parametrize("change", [COPY, "UPDATE connections SET token = CAST(x'00ff' AS TEXT), repos = x'00ff' WHERE org_id = 'tea-shop'"])
def test_a_record_that_cannot_be_read_does_not_stop_a_key_change_or_the_list(monkeypatch, change):
    database(change)
    assert run("list").returncode == 0
    use_keys(monkeypatch, NEXT_KEY, KEY)
    assert store().change_key() == (1, 1)
    assert store().load(caller("coffee-shop"), "github").token == TOKENS["coffee-shop"]


# ---- limits ----

async def test_one_company_at_its_limit_does_not_stop_the_other(monkeypatch):
    monkeypatch.setattr(core, "MAX_CALLERS", 2)
    async with gateway() as http:
        for _ in range(30):
            assert "data" in await ask(http, "tea-shop", "tea/web")
        await ask(http, "tea-shop", "tea/web", user="ravi")
        for user in ("asha", "zoya"):  # this person's limit, and no room for another person of this company
            assert (await ask(http, "tea-shop", "tea/web", user=user))["error"]["code"] == "RATE_LIMITED"
        for user in ("asha", "zoya"):  # the same names in the other company
            assert "data" in await ask(http, "coffee-shop", "coffee/web", user=user)


# ---- nothing leaks ----

async def test_neither_token_nor_key_is_written_or_shown_anywhere(monkeypatch, caplog, capfd):
    caplog.set_level("DEBUG")
    replies, answers = [], iter([200, 401, 403, 500, 500])

    def answer(request):
        if (status := next(answers, None)) is None:
            raise RuntimeError(request.headers["authorization"])
        return httpx2.Response(status, json=[issue(1, "tea/web")] if status == 200 else {"message": request.headers["authorization"]})
    monkeypatch.setattr(github, "_transport", httpx2.MockTransport(answer))
    settings = hosted.load_settings()
    async with gateway() as http:
        for _ in range(5):
            replies.append(await ask(http, "tea-shop", "tea/web"))
        replies.append(await call(http, signed(), "list_connections"))
        database(COPY)
        replies.append(await ask(http, "tea-shop", "tea/web"))
    connection = store().load(caller("coffee-shop"), "github")
    out = capfd.readouterr()
    shown = "\n".join([json.dumps(replies), repr(settings), str(vars(store())), repr(connection), str(connection), repr(store().rows()), json.dumps(rows()),
                       caplog.text, out.out, out.err]).encode() + files()
    for private in (*TOKENS.values(), "TEA0TOKEN", KEY, SECRET):
        assert private.encode() not in shown and private.lower().encode() not in shown.lower()
    assert bytes.fromhex(KEY) not in shown


# ---- the commands ----

def run(*args, typed="", **env):
    return subprocess.run([sys.executable, "connections.py", *args], cwd=ROOT, env=os.environ | env, input=typed, capture_output=True, text=True,
                          timeout=30, start_new_session=True)  # no terminal


def typed(text, *args):
    """Runs the command in a terminal of its own and types the text at the prompt."""
    pid, terminal = pty.fork()
    if pid == 0:
        os.chdir(ROOT)
        os.execv(sys.executable, [sys.executable, "connections.py", *args])
    shown = b""
    while b"hidden):" not in shown:
        shown += os.read(terminal, 1000)
    time.sleep(0.1)
    os.write(terminal, text.encode() + b"\n")
    while True:
        try:
            part = os.read(terminal, 1000)
        except OSError:
            part = b""
        if not part:
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), shown.decode()
        shown += part


def test_add_asks_for_the_token_and_never_shows_it():
    code, shown = typed("ghp_BOOK0TOKEN", "add", "book-shop", "github", "Book/Web", "book/app")
    assert code == 0 and "book/app, book/web" in shown and "BOOK0TOKEN" not in shown
    assert store().load(caller("book-shop", ["book/web"]), "github") == core.Connection("ghp_BOOK0TOKEN", frozenset(["book/web"]))
    code, shown = typed("not a token", "add", "tea-shop", "github", "tea/web")
    assert code == 1 and "not a token" not in shown and store().load(caller("tea-shop"), "github").token == TOKENS["tea-shop"]
    listed = run("list")
    assert listed.returncode == 0 and "book-shop" in listed.stdout and "coffee/web" in listed.stdout and "ghp_" not in listed.stdout + listed.stderr


def test_a_token_is_not_taken_as_an_argument_or_from_a_pipe():
    r = run("add", "tea-shop", "github", "tea/web", "ghp_TYPED0HERE")
    assert r.returncode == 1 and "TYPED0HERE" not in r.stdout + r.stderr
    for piped in ("", "ghp_PIPED0TOKEN\n"):
        r = run("add", "tea-shop", "github", "tea/web", typed=piped)
        assert r.returncode == 1 and "terminal" in r.stderr and "Traceback" not in r.stderr
    assert store().load(caller("tea-shop"), "github").token == TOKENS["tea-shop"]


async def test_disconnect_and_delete_work_without_a_key_and_touch_one_company():
    async with gateway() as http:
        for company in TOKENS:
            await ask(http, company, "shared/site")
    no_key = {"GATEWAY_DATA_KEY": ""}  # lost
    assert run("disconnect", "tea-shop", "github", **no_key).returncode == 0
    assert run("disconnect", "tea-shop", "github", **no_key).returncode == 1
    r = run("delete-company", "coffee-shop", **no_key)
    assert r.returncode == 0 and "1 connections and 1 log entries" in r.stdout
    assert store().rows() == [] and [row["org_id"] for row in rows()] == ["tea-shop"]
    assert run("list", **no_key).returncode == 0


def test_change_key_by_command_says_when_the_old_key_can_go():
    for bad in ({"GATEWAY_DATA_KEY": ""}, {"GATEWAY_DATA_KEY": "ab" * 32}, {"GATEWAY_DATA_KEY_OLD": KEY}):
        assert run("change-key", **bad).returncode == 1
    r = run("change-key", GATEWAY_DATA_KEY=NEXT_KEY)  # the old key was forgotten
    assert r.returncode == 1 and "Keep" in r.stderr and "tea-shop" in r.stderr and KEY not in r.stderr
    r = run("change-key", GATEWAY_DATA_KEY=NEXT_KEY, GATEWAY_DATA_KEY_OLD=KEY)
    assert r.returncode == 0 and "Changed: 2" in r.stdout and "You can remove GATEWAY_DATA_KEY_OLD" in r.stdout and NEXT_KEY not in r.stdout + r.stderr
