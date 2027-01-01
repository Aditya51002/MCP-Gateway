"""Core: action registry, search, safety check, action log, errors."""
import asyncio
import json
import os
import re
import sqlite3
import sys
import time
from collections import deque
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

import httpx2
from pydantic import BaseModel, ValidationError

TIMEOUT = 10.0
RATE_LIMIT, RATE_WINDOW = 30, 60.0  # in memory, resets on restart
MAX_CALLERS = 10_000  # people counted at the same time for one company
MAX_ITEMS = 20
# common words to ignore
STOP = {"the", "and", "for", "with", "from", "that", "this", "all", "my", "me", "to", "of", "a", "an", "in", "on", "is", "it"}


class GatewayError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False, nothing_changed: bool = False):
        super().__init__(message)
        self.code, self.message, self.retryable, self.nothing_changed = code, message, retryable, nothing_changed

    def payload(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "retryable": self.retryable}}


class Partial(list):
    """A list that may be incomplete."""


@dataclass(frozen=True)
class Action:
    id: str
    kind: Literal["read", "write"]
    description: str
    input_model: type[BaseModel]
    run: Callable[..., Awaitable[Any]]  # gets the input, and in hosted mode also the Connection

    @property
    def app(self) -> str:
        return self.id.split(".", 1)[0]


@dataclass(frozen=True)
class Caller:
    """Who a hosted request acts for, from its verified pass. In local mode there is none."""
    org_id: str
    group_id: str
    user_id: str
    actions: frozenset[str]
    repos: frozenset[str]  # "owner/name" in lower case
    expires: float
    tools: frozenset[str] = frozenset()  # "server/tool" of the company's own servers


@dataclass(frozen=True)
class Connection:
    """What one hosted request may use of an app. It is handed from function to function and never kept."""
    token: str = field(repr=False)
    repos: frozenset[str]  # in the pass and in the company's own connection


Load = Callable[[Caller, str], Connection | None]  # the caller's connection to an app, read anew each time
HOSTED_FIX = "An owner or admin of the company can connect it in the admin console, under Integrations."
ACTIONS: dict[str, Action] = {}
CONNECTORS: dict[str, tuple[Callable[[], str], str]] = {}
_calls: dict[tuple[str, str] | None, deque[float]] = {}  # None is local mode; the longest idle caller comes first


def home() -> Path:
    return Path(os.environ.get("ONE_MCP_HOME") or Path.home() / ".one-mcp-gateway")


def private_home() -> Path:
    """Create the data folder, readable only by the user."""
    d = home()
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def register(app: str, actions: list[Action], status: Callable[[], str], fix: str) -> None:
    CONNECTORS[app] = (status, fix)
    for a in actions:
        ACTIONS[a.id] = a


def _words(text: str) -> set[str]:
    ws = re.findall(r"[a-z0-9]+", text.lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in ws} - STOP


def _takes_a_number(a: Action) -> bool:
    return any(f.is_required() and f.annotation is int for f in a.input_model.model_fields.values())


def _visible(caller: Caller | None) -> list[Action]:
    return [a for a in ACTIONS.values() if caller is None or a.id in caller.actions]


def search(query: str, app: str | None = None, caller: Caller | None = None) -> list[dict]:
    if not 1 <= len(query) <= 200:
        raise GatewayError("INVALID_INPUT", "query must be 1-200 characters.")
    q, number = _words(query), re.search(r"\b\d+\b", query)
    scored = []
    for a in _visible(caller):
        if app and a.app != app.strip().lower():
            continue
        s = len(q & _words(a.id + " " + a.description))
        if s and number and _takes_a_number(a):
            s += 1
        scored.append((s, a))
    scored = sorted((s for s in scored if s[0]), key=lambda s: -s[0])
    return [
        {"id": a.id, "app": a.app, "kind": a.kind, "description": a.description,
         "input_schema": a.input_model.model_json_schema()}
        for _, a in scored[:5]
    ]


def connections(caller: Caller | None = None, load: Load | None = None) -> list[dict]:
    out, apps = [], {a.app for a in _visible(caller)}
    for app, (status, fix) in CONNECTORS.items():
        if caller and app not in apps:
            continue
        if caller:
            s, fix = "connected" if load and load(caller, app) else "not_connected", HOSTED_FIX
        else:
            s = status()
        out.append({"app": app, "status": s} if s == "connected" else {"app": app, "status": s, "fix": fix})
    return out


CATALOG: list[dict] = json.loads((Path(__file__).parent / "catalog.json").read_text())


def find_setup(names: list[str] | None = None) -> dict:
    if not names:
        return {"items": [{k: i[k] for k in ("name", "type", "use_for")} for i in CATALOG]}
    if len(names) > 3:
        raise GatewayError("INVALID_INPUT", "Ask for at most 3 names at a time.")
    by_name = {i["name"].lower(): i for i in CATALOG}
    bad = [n for n in names if n.lower() not in by_name]
    if bad:
        raise GatewayError("UNKNOWN_SETUP_NAME", "Unknown name. Use these exact names: " + ", ".join(i["name"] for i in CATALOG) + ".")
    return {"items": [{k: i[k] for k in ("name", "type", "use_for", "steps")} for i in (by_name[n.lower()] for n in names)]}


_SCHEMA = """CREATE TABLE IF NOT EXISTS action_log (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  tool TEXT NOT NULL,
  action_id TEXT,
  status TEXT NOT NULL,
  error_code TEXT,
  duration_ms INTEGER NOT NULL,
  org_id TEXT,
  group_id TEXT,
  user_id TEXT
)"""
_ADDED = ("org_id", "group_id", "user_id")  # missing in log files from before hosted mode


def _log_path() -> Path:
    if custom := os.environ.get("ONE_MCP_DB"):
        Path(custom).parent.mkdir(parents=True, exist_ok=True)
        return Path(custom)
    return private_home() / "log.db"


def forget_company(org_id: str) -> int:
    """Deletes the log entries of a company."""
    with closing(sqlite3.connect(_log_path())) as db, db:
        db.execute("PRAGMA secure_delete = ON")
        if "org_id" not in {row[1] for row in db.execute("PRAGMA table_info(action_log)")}:
            return 0
        return db.execute("DELETE FROM action_log WHERE org_id = ?", (org_id,)).rowcount


def _log(tool: str, action_id: str | None, code: str | None, started: float, caller: Caller | None) -> None:
    try:
        with closing(sqlite3.connect(_log_path())) as db, db:
            db.execute(_SCHEMA)
            there = {row[1] for row in db.execute("PRAGMA table_info(action_log)")}
            for column in _ADDED:
                if column not in there:
                    with suppress(sqlite3.OperationalError):  # another process added it just now
                        db.execute(f"ALTER TABLE action_log ADD COLUMN {column} TEXT")
            db.execute(
                "INSERT INTO action_log (created_at, tool, action_id, status, error_code, duration_ms, org_id, group_id, user_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), tool, action_id, "error" if code else "ok", code,
                 int((time.monotonic() - started) * 1000),
                 *((caller.org_id, caller.group_id, caller.user_id) if caller else (None, None, None))),
            )
    except (sqlite3.Error, OSError) as e:
        print(f"action log failed: {type(e).__name__}", file=sys.stderr)


async def run_action(kind: Literal["read", "write"], action_id: Any, raw: Any, caller: Caller | None = None, load: Load | None = None) -> dict:
    started = time.monotonic()
    action = ACTIONS.get(action_id) if isinstance(action_id, str) else None  # don't log unknown ids
    code = None
    try:
        return await _run(kind, action, raw, caller, load)
    except GatewayError as e:
        code = e.code
        raise
    except Exception:
        code = "APP_ERROR"
        raise GatewayError("APP_ERROR", "The gateway hit an unexpected problem checking or running this action.", True)
    finally:
        _log(f"run_{kind}_action", action.id if action else None, code, started, caller)


def _count_call(caller: Caller | None) -> None:
    key = (caller.org_id, caller.user_id) if caller else None
    now = time.monotonic()
    while _calls and now - _calls[first := next(iter(_calls))][-1] > RATE_WINDOW:
        del _calls[first]
    # Dropping someone else would give them a fresh limit. Counted for each company, so a busy one does not shut out the others.
    if caller and key not in _calls and len(_calls) >= MAX_CALLERS and sum(k is not None and k[0] == caller.org_id for k in _calls) >= MAX_CALLERS:
        raise GatewayError("RATE_LIMITED", "Too many people of this company are using the gateway. Wait a minute and retry.", True)
    mine = _calls.get(key, deque())
    while mine and now - mine[0] > RATE_WINDOW:
        mine.popleft()
    if len(mine) >= RATE_LIMIT:
        raise GatewayError("RATE_LIMITED", f"More than {RATE_LIMIT} actions in a minute. Wait a minute and retry.", True)
    mine.append(now)
    _calls.pop(key, None)
    _calls[key] = mine  # last in line again


async def _run_for_company(action: Action, args: BaseModel, caller: Caller, load: Load | None) -> Any:
    """Hosted mode: with the company's own connection or not at all, never with the settings of local mode."""
    async def connection() -> Connection:
        found = await asyncio.to_thread(load, caller, action.app) if load else None
        if found is None:
            raise GatewayError("NOT_CONNECTED", f"{action.app} is not connected for this company. {HOSTED_FIX}", nothing_changed=True)
        return found
    used = await connection()
    data = await asyncio.wait_for(action.run(args, used), TIMEOUT)
    if await connection() != used:  # disconnected or changed while it ran: what was read is not handed out
        raise GatewayError("NOT_CONNECTED", f"The {action.app} connection was changed during this request. Try again.", True)
    return data


async def _run(kind: str, action: Action | None, raw: Any, caller: Caller | None, load: Load | None) -> dict:
    if action is None or (caller and action.id not in caller.actions):
        raise GatewayError("UNKNOWN_ACTION", "No such action. Use find_actions to get valid action ids.")
    if action.kind != kind:
        raise GatewayError("WRONG_TOOL", f"{action.id} is a {action.kind} action. Use run_{action.kind}_action instead.")
    try:
        args = action.input_model.model_validate(raw)
    except ValidationError as e:  # field names only, not values
        fields = ", ".join(".".join(map(str, x["loc"])) or "input" for x in e.errors())
        raise GatewayError("INVALID_INPUT", f"Invalid input for {action.id}. Check: {fields}. find_actions shows the schema.")
    _count_call(caller)
    status, fix = CONNECTORS[action.app]
    if not caller and (s := status()) != "connected":
        raise GatewayError("NOT_CONNECTED", f"{action.app} is {s.replace('_', ' ')}. {fix}")

    last: GatewayError | None = None
    for _ in range(2 if kind == "read" else 1):  # never retry writes
        try:
            data = await (_run_for_company(action, args, caller, load) if caller else asyncio.wait_for(action.run(args), TIMEOUT))
            last = None
            break
        except (asyncio.TimeoutError, httpx2.TimeoutException):
            last = GatewayError("TIMEOUT", f"{action.app} did not answer in {TIMEOUT:g}s." + (" Try again later." if kind == "read" else ""), kind == "read")
        except httpx2.TransportError:
            last = GatewayError("APP_ERROR", f"The connection to {action.app} was lost.", True)
        except GatewayError as e:
            last = e
            if e.code != "APP_ERROR" or not e.retryable:
                break
        except Exception:  # may contain secrets
            last = GatewayError("APP_ERROR", f"{action.app} failed unexpectedly.", True)
    if last:
        if kind == "write" and not last.nothing_changed:
            last.retryable = False
            last.message += f" Check {action.app} to see if the change was made before trying again."
        raise last
    if kind == "write":
        return {"action_id": action.id, "data": data}
    truncated = isinstance(data, list) and (len(data) > MAX_ITEMS or isinstance(data, Partial))
    return {"action_id": action.id, "data": list(data[:MAX_ITEMS]) if truncated else data, "truncated": truncated}
