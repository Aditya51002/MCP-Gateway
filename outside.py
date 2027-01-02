"""Hosted mode: MCP servers that a company added itself. Everything that reaches them goes through here.

Such a server may be hostile, and its address may lead into our own network. So each new connection looks the name up, refuses it if any of
its addresses is not public, and goes to an address that was checked. What a server says is data: it is limited, and never in a log or an error.
"""
import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import socket
import ssl
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpcore2  # comes with httpx2
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest, PaginatedRequestParams
from pydantic import TypeAdapter

import core
from connections import Server, Store
from core import Caller, GatewayError

CONNECT_SECONDS, CALL_SECONDS, CHECK_SECONDS = 5, 15, 3
MAX_REPLY = 2 * 1024 * 1024  # bytes of everything a server sends during one load or one run
MAX_REQUESTS = 30  # of ours during one load or one run
MAX_TOOLS, MAX_DESCRIPTION, MAX_SCHEMA, MAX_DEFINITION = 100, 4_000, 32_000, 80_000
MAX_RESULT = 20_000
AT_ONCE = 4  # loads and runs of one company
TOOL_NAME = r"[A-Za-z0-9_.-]{1,128}"

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# The last part starts with a letter, so no spelling of an IP address fits. No question mark: a key in the address would be stored readable.
_ADDRESS = re.compile(rf"https://((?:{_LABEL}\.)+(?=[a-z]){_LABEL})(?::([1-9][0-9]{{0,4}}))?(/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*)?", re.IGNORECASE)
# Not public, or a way to other addresses, whatever the version of Python says about them.
_REFUSED = [ipaddress.ip_network(n) for n in (
    "192.0.0.0/24", "192.88.99.0/24", "168.63.129.16/32",  # special use, 6to4 relays, the metadata service of Azure
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20",  # Teredo and other special use, examples, 6to4, examples
)]
_PUBLIC_V6 = ipaddress.ip_network("2000::/3")  # outside of it are ::1, ::ffff:10.0.0.1, 64:ff9b::10.0.0.1, fc00::, fe80::, ff00:: and more

# The library writes names, results and addresses of a server to its log.
for _name in ("client", "mcp.client", "mcp.shared", "httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.CRITICAL + 1)
logger = logging.getLogger("gateway")

# shortcut: counted in this process, count in the database if several gateways share the work
_running: Counter[str] = Counter()
_looking_up: Counter[str] = Counter()
# Its own threads: a lookup cannot be stopped, and the other work of the gateway must not wait for slow ones.
_lookups = ThreadPoolExecutor(32, "lookup")
# Replies as they came: the types of the library drop what they do not know, and we want to notice every change. Its call_tool would also check
# the result with the server's own patterns, in this process.
_RAW = TypeAdapter(dict[str, Any])

ADDRESS_RULE = "Use an address like https://tools.example.com/mcp: https, a full name and no IP address, without user name, password, ? or #."
# One text for a name that does not exist and for one that leads into our network: the difference would show what is inside.
REFUSED = ("ADDRESS_REFUSED", "This address cannot be used. It must be the name of a server on the public internet.")
UNREACHABLE = ("SERVER_ERROR", "The server could not be reached, or its certificate is not valid.", True)
REDIRECTED = ("SERVER_ERROR", "The server sends us on to another address. Enter the final address.")
TOO_LARGE = ("SERVER_ERROR", "The server sent more than the gateway accepts.")
PACKED = ("SERVER_ERROR", "The server sent a compressed reply, which the gateway does not accept.")
TOKEN_REFUSED = ("SERVER_ERROR", "The server did not accept the access token, or it needs one.")
TOO_MANY = ("SERVER_ERROR", f"The server offers more than {MAX_TOOLS} tools.")
BROKEN = ("SERVER_ERROR", "The server did not answer as an MCP server should.")
TOO_SLOW = ("TIMEOUT", f"The server did not finish within {CALL_SECONDS} seconds.", True)
BUSY = ("RATE_LIMITED", "Too many requests to this company's own servers are running. Try again in a moment.", True)
CHANGED = ("TOOL_CHANGED", "The server changed this tool after it was allowed. An owner or admin of the company has to allow it again.")


# ---- safe connections ----

def clean_address(text: str) -> str:
    """The address in one spelling. Raises if it is not one that we use."""
    found = _ADDRESS.fullmatch(text) if len(text) <= 500 else None
    if not found or len(found[1]) > 253 or not (found[2] is None or int(found[2]) == 443 or 1024 <= int(found[2]) <= 65535):
        raise GatewayError("INVALID_INPUT", ADDRESS_RULE)
    port = f":{found[2]}" if found[2] and found[2] != "443" else ""
    return str(httpx2.URL(f"https://{found[1].lower()}{port}{found[3] or '/'}"))  # as the library will write it


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and (ip not in _PUBLIC_V6 or (int(ip) >> 32) & 0xFDFFFFFF == 0x5EFE):  # the second is ISATAP, with an IPv4 address inside
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved and not any(ip.version == n.version and ip in n for n in _REFUSED)


def _is_this_computer(address: str) -> bool:
    """Also for a public address of ours: on the way to ourselves, both ends have the same address. Nothing is sent."""
    with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect((address, 9))
        except OSError:  # no way there at all
            return False
        return s.getsockname()[0] == s.getpeername()[0]


def _look_up(host: str) -> list[str]:
    # With the dot at the end, the computer does not try the name inside our own domain.
    return [str(found[4][0]) for found in socket.getaddrinfo(host + ".", None, type=socket.SOCK_STREAM)]


def _checked(host: str) -> list[str]:
    """All addresses of the name, or none if one of them is not public."""
    try:
        addresses = list(dict.fromkeys(_look_up(host)))
    except (OSError, UnicodeError):
        return []
    return addresses if all(is_public(a) and not _is_this_computer(a) for a in addresses) else []


async def addresses_of(org_id: str, host: str) -> list[str]:
    if _looking_up[org_id] >= AT_ONCE:  # also counts those that nobody waits for any more
        raise GatewayError(*BUSY)
    _looking_up[org_id] += 1
    lookup = asyncio.get_running_loop().run_in_executor(_lookups, _checked, host)
    lookup.add_done_callback(lambda _: _less(_looking_up, org_id))
    return await asyncio.shield(lookup)


async def check_address(org_id: str, address: str) -> None:
    """An early answer for the admin. It protects nothing: every connection checks again."""
    try:
        async with asyncio.timeout(CONNECT_SECONDS):
            if await addresses_of(org_id, _ADDRESS.fullmatch(address)[1]):
                return
    except TimeoutError:
        pass
    raise GatewayError(*REFUSED)


def _less(counter: Counter[str], org_id: str) -> None:
    counter[org_id] -= 1
    if counter[org_id] <= 0:
        del counter[org_id]


async def _dial(address: str, port: int) -> httpcore2.AsyncNetworkStream:
    """Gets a checked IP address, so nothing is looked up here. Tests put their own in its place."""
    return await httpcore2.AnyIOBackend().connect_tcp(address, port, CONNECT_SECONDS)


def _certificates() -> ssl.SSLContext:
    """Checks the certificate and its name, without the settings in the environment. Tests put their own in its place."""
    return httpx2.create_ssl_context(trust_env=False)


class _Call:
    """What one load or one run has used up, and why it was stopped."""

    def __init__(self, server: Server):
        self.server, self.bytes, self.requests = server, 0, 0
        self.task: asyncio.Task | None = None
        self.stopped: tuple | None = None  # nothing more is sent
        self.hint: tuple | None = None  # tells why, if it fails in the end

    def stop(self, why: tuple) -> httpx2.TransportError:
        self.stopped = self.stopped or why
        if self.task:  # the library has other streams open, and would wait for them
            self.task.cancel()
        return httpx2.TransportError("stopped")


class _Network(httpcore2.AsyncNetworkBackend):
    """Looks the name up and checks it for every new connection. The TLS layer on top still gets the name and checks the certificate with it."""

    def __init__(self, call: _Call):
        self._call = call

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        async with asyncio.timeout(CONNECT_SECONDS):
            try:
                addresses = await addresses_of(self._call.server.org_id, host)
            except GatewayError:
                raise self._call.stop(BUSY) from None
            if not addresses:
                raise self._call.stop(REFUSED)
            for address in addresses[:3]:
                with suppress(httpcore2.ConnectError, httpcore2.ConnectTimeout):
                    return await _dial(address, port)
        raise httpcore2.ConnectError("no address answered")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise self._call.stop(REFUSED)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _Counted(httpx2.AsyncByteStream):
    def __init__(self, call: _Call, stream: Any):
        self._call, self._stream = call, stream

    async def __aiter__(self):
        try:
            async for part in self._stream:
                self._call.bytes += len(part)
                if self._call.bytes > MAX_REPLY:
                    raise self._call.stop(TOO_LARGE)
                yield part
        except (httpcore2.NetworkError, httpcore2.ProtocolError, httpcore2.TimeoutException):
            raise httpx2.ReadError("lost") from None

    async def aclose(self) -> None:
        await self._stream.aclose()


class _Transport(httpx2.AsyncBaseTransport):
    """The only way out. Made without a proxy, and it stops at a redirect, which the MCP library would otherwise follow on the same server."""

    def __init__(self, call: _Call):
        self._call = call
        self._pool = httpcore2.AsyncConnectionPool(ssl_context=_certificates(), network_backend=_Network(call), max_connections=AT_ONCE)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        call, url = self._call, request.url
        call.requests += 1
        if call.stopped or call.requests > MAX_REQUESTS:
            raise call.stop(BROKEN)
        if str(url) != call.server.address:  # it holds the token
            raise call.stop(REDIRECTED)
        try:
            reply = await self._pool.handle_async_request(httpcore2.Request(
                request.method, httpcore2.URL(scheme=url.raw_scheme, host=url.raw_host, port=url.port, target=url.raw_path),
                headers=request.headers.raw, content=request.stream, extensions=request.extensions))
        except (httpcore2.NetworkError, httpcore2.ProtocolError, httpcore2.TimeoutException, TimeoutError):
            call.hint = UNREACHABLE
            raise httpx2.ConnectError("no connection") from None
        response = httpx2.Response(reply.status, headers=reply.headers, stream=_Counted(call, reply.stream), extensions=reply.extensions)
        why = None
        if 300 <= reply.status < 400:
            why = REDIRECTED
        elif response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            why = PACKED  # we asked for none, and a small one can grow without end
        elif reply.status in (401, 403):
            call.hint = TOKEN_REFUSED
        if why:
            await response.aclose()
            raise call.stop(why)
        return response

    async def aclose(self) -> None:
        await self._pool.aclose()


@asynccontextmanager
async def _session(call: _Call):
    server = call.server
    headers = {"Accept-Encoding": "identity", "User-Agent": "one-mcp-gateway"} | ({"Authorization": f"Bearer {server.token}"} if server.token else {})
    async with httpx2.AsyncClient(transport=_Transport(call), headers=headers, trust_env=False, follow_redirects=False,
                                  timeout=httpx2.Timeout(CALL_SECONDS, connect=CONNECT_SECONDS)) as http:
        # No goodbye at the end: the library would wait for the answer longer than our limit. The server drops the session by itself.
        reach = streamable_http_client(server.address, http_client=http, terminate_on_close=False, max_sse_event_size=MAX_REPLY)
        async with Client(reach, cache=None) as client:
            yield client.session


async def _limited(server: Server, work: Callable[[_Call], Awaitable[Any]]) -> Any:
    """Within the time, and only a few at once for each company. Of an error only our own words remain."""
    if _running[server.org_id] >= AT_ONCE:
        raise GatewayError(*BUSY)
    _running[server.org_id] += 1
    call = _Call(server)
    task = call.task = asyncio.ensure_future(work(call))

    def ended(_) -> None:  # which can be later than we wait for it
        _less(_running, server.org_id)
        if not task.cancelled():
            task.exception()  # else Python writes it to the log
    task.add_done_callback(ended)
    try:
        done, _ = await asyncio.wait({task}, timeout=CALL_SECONDS)
    finally:
        task.cancel()
    if not done:
        raise GatewayError(*TOO_SLOW)
    if call.stopped or task.cancelled() or task.exception():
        raise GatewayError(*(call.stopped or call.hint or BROKEN))
    return task.result()


# ---- tools ----

def fingerprint(tool: dict) -> str:
    """Of everything the server says about a tool."""
    return hashlib.sha256(json.dumps(tool, sort_keys=True).encode()).hexdigest()


def _is_acceptable(tool: dict) -> bool:
    texts = [tool.get(name) for name in ("title", "description")]
    schemas = [tool.get(name) for name in ("inputSchema", "outputSchema")]
    return (bool(re.fullmatch(TOOL_NAME, tool["name"])) and all(t is None or len(t) <= MAX_DESCRIPTION for t in texts)
            and all(len(json.dumps(s)) <= MAX_SCHEMA for s in schemas) and len(json.dumps(tool)) <= MAX_DEFINITION)


async def _list(session: Any, call: _Call) -> dict[str, dict]:
    """All tools by their name, as the server sent them."""
    found: dict[str, dict] = {}
    cursor = None
    while True:
        page = await session.send_request(ListToolsRequest(params=PaginatedRequestParams(cursor=cursor) if cursor else None), _RAW)
        for tool in page["tools"]:
            if len(found) >= MAX_TOOLS:
                raise call.stop(TOO_MANY)
            if tool["name"] in found:
                raise call.stop(BROKEN)
            found[tool["name"]] = tool
        cursor = page.get("nextCursor")
        if not cursor:
            return found


def _repeats_token(server: Server, said: Any) -> bool:
    return bool(server.token) and server.token in json.dumps(said)


async def read_tools(server: Server) -> tuple[list[dict], int]:
    """The tools, and how many were left out because their name, a text or a schema is not acceptable."""
    async def work(call: _Call):
        async with _session(call) as session:
            tools = list((await _list(session, call)).values())
        if _repeats_token(server, tools):
            raise call.stop(BROKEN)
        good = [t for t in tools if _is_acceptable(t)]
        return good, len(tools) - len(good)
    return await _limited(server, work)


async def _call_tool(server: Server, tool: str, allowed: str, schema: Any, value: dict) -> dict:
    async def work(call: _Call):
        await _check_input(call, schema, value)
        async with _session(call) as session:
            async def compare() -> None:
                now = (await _list(session, call)).get(tool)
                if now is None or fingerprint(now) != allowed:
                    raise call.stop(CHANGED)
            await compare()
            said = await session.send_request(CallToolRequest(params=CallToolRequestParams(name=tool, arguments=value)), _RAW)
            await compare()  # it may have changed just before the call; then nobody gets the result
        if not isinstance(said.get("content"), list) or _repeats_token(server, said):
            raise call.stop(BROKEN)
        return said
    said = await _limited(server, work)
    texts = [part["text"] for part in said["content"] if part.get("type") == "text"]
    text = "\n".join(texts) or (json.dumps(said["structuredContent"], ensure_ascii=False) if said.get("structuredContent") else "")
    return {"text": text[:MAX_RESULT], "failed": bool(said.get("isError")), "truncated": len(text) > MAX_RESULT or len(texts) < len(said["content"])}


async def _check_input(call: _Call, schema: Any, value: dict) -> None:
    """In a process of its own, without our environment: a pattern of the server can take forever, and only a process can be stopped."""
    process = await asyncio.create_subprocess_exec(sys.executable, "-I", str(Path(__file__).with_name("schema_check.py")), env={},
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    answer = b""
    try:
        with suppress(TimeoutError):
            async with asyncio.timeout(CHECK_SECONDS):
                answer, _ = await process.communicate(json.dumps([schema, value]).encode())
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if answer == b"ok":
        return
    if answer.startswith(b"no "):
        raise call.stop(("INVALID_INPUT", f"The input does not fit the schema of the tool. Check: {answer[3:].decode(errors='replace')}"))
    raise call.stop(("TOOL_UNUSABLE", "The input cannot be checked with the schema of this tool, so the tool is not used."))


async def run_tool(store: Store, caller: Caller, server_name: str, tool: str, value: dict) -> dict:
    """Only a tool that the pass names, that an admin allowed and marked as read-only, and that has not changed since."""
    started, code = time.monotonic(), None
    try:
        return await _run(store, caller, server_name, tool, value)
    except GatewayError as e:
        code = e.code
        raise
    except Exception as e:  # only the kind: its text can quote the server
        logger.warning("Running a tool of a company's own server failed (%s)", type(e).__name__)
        code = "APP_ERROR"
        raise GatewayError("APP_ERROR", "The gateway hit an unexpected problem running this tool.", True) from None
    finally:
        core._log("run_server_tool", None, code, started, caller)  # without the name, which is the server's text


async def _run(store: Store, caller: Caller, server_name: str, tool: str, value: dict) -> dict:
    if f"{server_name}/{tool}" not in caller.tools:
        raise GatewayError("UNKNOWN_ACTION", "No such tool for this request.")
    core._count_call(caller)
    used = await asyncio.to_thread(store.tool, caller.org_id, server_name, tool)
    if used is None:
        raise GatewayError("NOT_CONNECTED", f"This server or tool is not connected for this company. {core.HOSTED_FIX}")
    server, known = used
    if known.changed:
        raise GatewayError(*CHANGED)
    if not known.allowed:
        raise GatewayError("TOOL_NOT_ALLOWED", "An owner or admin of the company has not allowed this tool.")
    if not known.read_only:
        raise GatewayError("WRITE_REFUSED", "This tool can change something, and such tools cannot be used yet.")
    try:
        data = await _call_tool(server, tool, known.fingerprint, json.loads(known.definition)["inputSchema"], value)
    except GatewayError as e:
        if e.code == "TOOL_CHANGED":
            await asyncio.to_thread(store.block_changed, caller.org_id, server_name, tool, known.fingerprint)
        raise
    if await asyncio.to_thread(store.tool, caller.org_id, server_name, tool) != used:  # what was read is not handed out
        raise GatewayError("NOT_CONNECTED", "The server or the tool was changed during this request. Try again.", True)
    return data
