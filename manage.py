"""Hosted mode: the connection of a company, managed over HTTP by the backend for the company's owners and admins.

hosted.PassGate has checked the pass before anything here runs: it is for one company and one of these actions.
No answer holds a token, and nothing of the request is repeated in an error or a log.
"""
import asyncio
import logging
import re
import time
from contextlib import suppress
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

from connections import TOKEN, Store, is_repo
from connectors import github
from core import GatewayError

APP, PATH = "github", "/connections/github"
ACTIONS = {("GET", PATH): "status", ("PUT", PATH): "connect", ("PATCH", PATH): "repos", ("DELETE", PATH): "disconnect", ("POST", f"{PATH}/test"): "test"}
MAX_BODY, BODY_SECONDS = 16 * 1024, 10
MAX_REPOS = 50
TESTS, TEST_WINDOW = 5, 60.0  # for each company
TEST_SECONDS, AT_ONCE = 15, 10
STATUS = {"INVALID_INPUT": 400, "PASS_EXPIRED": 401, "NOT_CONNECTED": 404, "CHANGED": 409, "RATE_LIMITED": 429}
logger = logging.getLogger("gateway")
# shortcut: kept in memory for each company with a connection, count in the database if several gateways share the work
_tests: dict[str, list[float]] = {}


class Change(BaseModel):
    model_config = ConfigDict(strict=True)
    repos: list[Annotated[str, Field(max_length=140)]] = Field(min_length=1, max_length=MAX_REPOS)
    version: str | None  # of the connection that the admin saw
    token: SecretStr | None = None


async def _change(request: Request, needs_token: bool) -> Change:
    change, body = None, bytearray()
    with suppress(ValidationError, TimeoutError):
        async with asyncio.timeout(BODY_SECONDS):
            async for part in request.stream():
                body += part
                if len(body) > MAX_BODY:
                    raise GatewayError("INVALID_INPUT", "The request is too large.")
        change = Change.model_validate_json(bytes(body))
    if change is None or not all(map(is_repo, change.repos)):
        raise GatewayError("INVALID_INPUT", f"Send 1 to {MAX_REPOS} repos as owner/name, and the version.")
    if needs_token and not (change.token and re.fullmatch(TOKEN, change.token.get_secret_value())):
        raise GatewayError("INVALID_INPUT", "This is not a GitHub token.")
    return change


def _count_test(org_id: str) -> None:
    now = time.monotonic()
    mine = _tests[org_id] = [t for t in _tests.get(org_id, []) if now - t < TEST_WINDOW]
    if len(mine) >= TESTS:
        raise GatewayError("RATE_LIMITED", f"More than {TESTS} tests in a minute. Wait a minute and retry.")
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


async def _run(request: Request) -> dict:
    action, org_id, store = (request.scope[name] for name in ("action", "org_id", "store"))
    change = await _change(request, action == "connect") if action in ("connect", "repos") else None
    if time.time() >= request.scope["expires"]:  # a body sent slowly can outlast the pass
        raise GatewayError("PASS_EXPIRED", "The pass for this request has expired.")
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
