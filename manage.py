"""Hosted mode: the connections and own servers of a company, managed over HTTP by the backend for the company's owners and admins.

hosted.PassGate has checked the pass before anything here runs: it is for one company, one of these actions and, where needed, one server.
No answer holds a token, and nothing of the request is repeated in an error or a log.
"""
import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

import outside
from connections import TOKEN, Store, is_repo
from connectors import github
from core import GatewayError

APP, PATH = "github", "/connections/github"
ACTIONS = {("GET", PATH): "status", ("PUT", PATH): "connect", ("PATCH", PATH): "repos", ("DELETE", PATH): "disconnect", ("POST", f"{PATH}/test"): "test",
           ("GET", "/connections/servers"): "servers.list", ("PUT", "/connections/server"): "server.save", ("DELETE", "/connections/server"): "server.remove",
           ("POST", "/connections/server/tools"): "server.load", ("PATCH", "/connections/server/tools"): "server.tool"}
FOR_A_SERVER = "server."  # the pass for these names the server too
SERVER_TOKEN = r"[A-Za-z0-9._~+/=-]{8,2048}"  # what can stand in the header, and never looks different in JSON
MAX_BODY, BODY_SECONDS = 16 * 1024, 10
MAX_REPOS = 50
TESTS, TEST_WINDOW = 5, 60.0  # for each company
TEST_SECONDS, AT_ONCE = 15, 10
STATUS = {"INVALID_INPUT": 400, "PASS_EXPIRED": 401, "NOT_CONNECTED": 404, "CHANGED": 409, "RATE_LIMITED": 429,
          "ADDRESS_REFUSED": 400, "TOO_MANY_SERVERS": 400, "UNKNOWN_TOOL": 404, "SERVER_ERROR": 502, "TIMEOUT": 504}
logger = logging.getLogger("gateway")
# shortcut: kept in memory for each company with a connection, count in the database if several gateways share the work
_tests: dict[str, list[float]] = {}


class Change(BaseModel):
    model_config = ConfigDict(strict=True)
    repos: list[Annotated[str, Field(max_length=140)]] = Field(min_length=1, max_length=MAX_REPOS)
    version: str | None  # of the connection that the admin saw
    token: SecretStr | None = None


class ServerChange(BaseModel):
    model_config = ConfigDict(strict=True)
    address: str
    version: str | None  # of the server that the admin saw, null for a new one
    token: SecretStr | None = None


class Load(BaseModel):
    model_config = ConfigDict(strict=True)
    version: str


class ToolChange(BaseModel):
    model_config = ConfigDict(strict=True)
    tool: str
    allowed: bool
    readOnly: bool
    version: str


async def _read(request: Request, kind: type[BaseModel], problem: str) -> Any:
    body = bytearray()
    with suppress(ValidationError, TimeoutError):
        async with asyncio.timeout(BODY_SECONDS):
            async for part in request.stream():
                body += part
                if len(body) > MAX_BODY:
                    raise GatewayError("INVALID_INPUT", "The request is too large.")
        return kind.model_validate_json(bytes(body))
    raise GatewayError("INVALID_INPUT", problem)


async def _change(request: Request, needs_token: bool) -> Change:
    problem = f"Send 1 to {MAX_REPOS} repos as owner/name, and the version."
    change = await _read(request, Change, problem)
    if not all(map(is_repo, change.repos)):
        raise GatewayError("INVALID_INPUT", problem)
    if needs_token and not (change.token and re.fullmatch(TOKEN, change.token.get_secret_value())):
        raise GatewayError("INVALID_INPUT", "This is not a GitHub token.")
    return change


def _count_test(org_id: str) -> None:
    now = time.monotonic()
    mine = _tests[org_id] = [t for t in _tests.get(org_id, []) if now - t < TEST_WINDOW]
    if len(mine) >= TESTS:
        raise GatewayError("RATE_LIMITED", f"More than {TESTS} tests or loads in a minute. Wait a minute and retry.")
    mine.append(now)


async def _test(store: Store, org_id: str) -> dict:
    """One read for each repo. What GitHub did not answer in time counts as not reachable."""
    connection = await asyncio.to_thread(store.connection, org_id, APP)
    if connection is None:
        raise GatewayError("NOT_CONNECTED", "github is not connected for this company.")
    _count_test(org_id)
    slots = asyncio.Semaphore(AT_ONCE)

    async def one(repo: str) -> str:
        async with slots:
            return await github.check(repo, connection)
    tasks = {repo: asyncio.create_task(one(repo)) for repo in sorted(connection.repos)}
    try:
        await asyncio.wait(tasks.values(), timeout=TEST_SECONDS)
        results = [{"repo": repo, "result": task.result() if task.done() else "unreachable"} for repo, task in tasks.items()]
    finally:
        for task in tasks.values():
            task.cancel()
    if await asyncio.to_thread(store.connection, org_id, APP) != connection:
        raise GatewayError("CHANGED", "The connection was changed during the test.")
    return {"results": results}


def _still_valid(request: Request) -> None:
    if time.time() >= request.scope["expires"]:  # a body sent slowly can outlast the pass
        raise GatewayError("PASS_EXPIRED", "The pass for this request has expired.")


async def _load(store: Store, org_id: str, name: str, version: str) -> dict:
    server = await asyncio.to_thread(store.server, org_id, name)
    if server is None:
        raise GatewayError("NOT_CONNECTED", "There is no such server, or its token cannot be read. Enter it again.")
    if server.version != version:
        raise GatewayError("CHANGED", "The server was changed in the meantime. Nothing was loaded.")
    _count_test(org_id)
    tools, skipped = await outside.read_tools(server)
    await asyncio.to_thread(store.save_tools, org_id, name, version, [(t["name"], json.dumps(t), outside.fingerprint(t)) for t in tools])
    return {"skipped": skipped}


async def _run_for_servers(request: Request) -> dict:
    """Every answer is the list of all servers, as it is after the change."""
    action, org_id, name, store = (request.scope[key] for key in ("action", "org_id", "server", "store"))
    extra: dict = {}
    if action == "server.save":
        change = await _read(request, ServerChange, "Send the address and the version, and the token if there is one.")
        token = change.token and change.token.get_secret_value()
        if token is not None and not re.fullmatch(SERVER_TOKEN, token):
            raise GatewayError("INVALID_INPUT", "This is not an access token: 8 to 2048 letters, digits and . _ ~ + / = -")
        address = outside.clean_address(change.address)
        _still_valid(request)
        _count_test(org_id)  # else this would be a way to try out many names
        await outside.check_address(org_id, address)
        await asyncio.to_thread(store.save_server, org_id, name, address, change.version, token)
    elif action == "server.load":
        load = await _read(request, Load, "Send the version.")
        _still_valid(request)
        extra = await _load(store, org_id, name, load.version)
    elif action == "server.tool":
        change = await _read(request, ToolChange, "Send the tool, allowed, readOnly and the version.")
        _still_valid(request)
        await asyncio.to_thread(store.set_tool, org_id, name, change.tool, change.allowed, change.readOnly, change.version)
    else:
        _still_valid(request)
        if action == "server.remove":
            extra = {"removed": await asyncio.to_thread(store.remove_server, org_id, name)}
    return {"servers": await asyncio.to_thread(store.servers, org_id)} | extra


async def _run(request: Request) -> dict:
    action, org_id, store = (request.scope[name] for name in ("action", "org_id", "store"))
    if action.startswith("server"):
        return await _run_for_servers(request)
    change = await _change(request, action == "connect") if action in ("connect", "repos") else None
    _still_valid(request)
    if action == "test":
        return await _test(store, org_id)
    before = {}
    if action == "disconnect":
        removed = await asyncio.to_thread(store.remove, org_id, APP)
        before = {"removed": bool(removed), "previous": removed[0] if removed else []}
    elif change:
        token = change.token.get_secret_value() if action == "connect" else None
        before = {"previous": await asyncio.to_thread(store.replace, org_id, APP, change.repos, change.version, token)}
    return await asyncio.to_thread(store.status, org_id, APP) | before


async def app(scope, receive, send) -> None:
    try:
        response = JSONResponse(await _run(Request(scope, receive)))
    except GatewayError as e:
        response = JSONResponse(e.payload(), STATUS.get(e.code, 500))
    except Exception as e:  # only the kind: its text can quote the request
        logger.warning("Managing a connection failed (%s)", type(e).__name__)
        response = JSONResponse(GatewayError("APP_ERROR", "The gateway could not do this.", True).payload(), 500)
    await response(scope, receive, send)
