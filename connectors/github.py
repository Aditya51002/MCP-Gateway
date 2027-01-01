"""GitHub connector: read issues. In local mode the token comes from GITHUB_TOKEN, in hosted mode from the Connection of the request."""
import os
import re
from typing import Literal

import httpx2
from pydantic import BaseModel, Field

from core import HOSTED_FIX, Action, Connection, GatewayError, Partial

FIX = ("Create a fine-grained GitHub token with only 'Issues: read' on the repos you need, "
       "and set it as GITHUB_TOKEN in the environment of this server (see README).")
OWNER = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$"
REPO = r"^\.{0,2}[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}$"  # blocks . and ..
PAGE, MAX_PAGES, WANT, HOPS = 100, 10, 21, 4
BODY_MAX = 2000
_transport = None
API = "https://api.github.com"


class ListIssues(BaseModel):
    owner: str = Field(pattern=OWNER)
    repo: str = Field(pattern=REPO)
    state: Literal["open", "closed", "all"] = "open"


class GetIssue(BaseModel):
    owner: str = Field(pattern=OWNER)
    repo: str = Field(pattern=REPO)
    issue_number: int = Field(ge=1)


def status() -> str:
    return "connected" if os.environ.get("GITHUB_TOKEN") else "not_connected"


def _fail(r: httpx2.Response, fix: str) -> GatewayError:
    code = r.status_code
    if code == 401:
        return GatewayError("NOT_CONNECTED", "GitHub rejected the token (expired or wrong). " + fix, nothing_changed=True)
    if code in (403, 429) and (r.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in r.headers or code == 429):
        return GatewayError("RATE_LIMITED", "GitHub rate limit reached. Wait a few minutes and try again.", True, nothing_changed=True)
    if code == 403:
        return GatewayError("APP_ERROR", "GitHub refused access. Check that the token has 'Issues: read' on this repo.", nothing_changed=True)
    if code == 404:
        return GatewayError("NOT_FOUND", "GitHub says this repo or issue does not exist, or the token cannot see it.", nothing_changed=True)
    return GatewayError("APP_ERROR", f"GitHub returned an error (HTTP {code}).", code >= 500, nothing_changed=code < 500)


async def _get(path: str, connection: Connection | None, params: dict | None = None) -> httpx2.Response:
    token = connection.token if connection else os.environ["GITHUB_TOKEN"]
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
              "X-GitHub-Api-Version": "2022-11-28"}
    async with httpx2.AsyncClient(base_url=API, headers=headers, transport=_transport, timeout=None) as c:
        for _ in range(HOPS):
            r = await c.get(path, params=params)
            if r.status_code not in (301, 302, 307, 308):
                break
            if connection:  # an issue that was moved leads to another repo, maybe one of another group
                raise GatewayError("NOT_FOUND", "GitHub has moved this repo or issue. The new place was not opened.")
            # only follow redirects on api.github.com
            nxt = httpx2.URL(str(r.url)).join(r.headers.get("location", ""))
            if nxt.scheme != "https" or nxt.host != httpx2.URL(API).host or nxt.port not in (None, 443):
                raise GatewayError("APP_ERROR", "GitHub redirected to another site. The request was not followed.")
            path, params = str(nxt), (None if nxt.query else params)
        else:
            raise GatewayError("APP_ERROR", "GitHub redirected too many times.")
    if r.status_code != 200:
        raise _fail(r, HOSTED_FIX if connection else FIX)
    return r


def _issue(i: dict) -> dict:
    return {"number": i["number"], "title": i["title"], "state": i["state"], "url": i["html_url"],
            "author": (i.get("user") or {}).get("login"), "labels": [l["name"] for l in i.get("labels", [])],
            "comments": i.get("comments", 0), "created_at": i["created_at"], "updated_at": i["updated_at"]}


def server_repos() -> list[str]:
    return [r for r in re.split(r"[,\s]+", os.environ.get("GITHUB_REPOS", "")) if r]


def _allowed(owner: str, repo: str, connection: Connection | None) -> None:
    """Check the repo against the connection in hosted mode, else against GITHUB_REPOS, if set."""
    if connection:
        if f"{owner}/{repo}".lower() not in connection.repos:  # names no other repo: they can belong to other groups
            raise GatewayError("INVALID_INPUT", f"{owner}/{repo} is not available in this group.", nothing_changed=True)
        return
    allowed = {r.lower(): r for r in server_repos()}
    if allowed and f"{owner}/{repo}".lower() not in allowed:
        raise GatewayError("INVALID_INPUT", f"{owner}/{repo} is not in GITHUB_REPOS, so this gateway will not read it. "
                                            f"Allowed: {', '.join(allowed.values())}.", nothing_changed=True)


async def list_issues(a: ListIssues, connection: Connection | None = None) -> list[dict]:
    _allowed(a.owner, a.repo, connection)
    out: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        batch = (await _get(f"/repos/{a.owner}/{a.repo}/issues", connection, {"state": a.state, "per_page": PAGE, "page": page})).json()
        out += [_issue(i) for i in batch if "pull_request" not in i]  # skip pull requests
        if len(out) >= WANT or len(batch) < PAGE:
            return out[:WANT]
    return Partial(out)


async def get_issue(a: GetIssue, connection: Connection | None = None) -> dict:
    _allowed(a.owner, a.repo, connection)
    i = (await _get(f"/repos/{a.owner}/{a.repo}/issues/{a.issue_number}", connection)).json()
    if "pull_request" in i:
        raise GatewayError("NOT_FOUND", f"#{a.issue_number} is a pull request, not an issue. This gateway reads issues only.")
    body = i.get("body") or ""
    return _issue(i) | {"body": body[:BODY_MAX], "body_truncated": len(body) > BODY_MAX}


async def check(repo: str, connection: Connection) -> Literal["works", "no_access", "token_refused", "unreachable"]:
    """One small read, to tell an admin whether the token can read the issues of this repo."""
    try:
        await _get(f"/repos/{repo}/issues", connection, {"state": "all", "per_page": 1})
        return "works"
    except GatewayError as e:
        if e.code == "NOT_CONNECTED":
            return "token_refused"
        return "unreachable" if e.retryable else "no_access"  # retryable: also when GitHub asks to wait
    except httpx2.HTTPError:
        return "unreachable"


ACTIONS = [
    Action("github.list_issues", "read", "List the issues in a GitHub repository: open bugs, feature requests and other tasks, or closed ones, or all of them. Use it to browse or count many issues at once. Pull requests are left out.", ListIssues, list_issues),
    Action("github.get_issue", "read", "Get one GitHub issue when you know its number (for example 42): its title, status, labels, author and full text. Use it to read a single issue.", GetIssue, get_issue),
]
