"""Hosted mode: each company's own connection to an app, encrypted in the gateway's database.

The commands, for the person who runs the gateway: python connections.py --help
"""
import argparse
import getpass
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import warnings
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import core
from connectors import github
from core import Caller, Connection, GatewayError

ID = r"^[A-Za-z0-9_-]{1,64}$"
APPS = ("github",)
KEY, OLD_KEY = "GATEWAY_DATA_KEY", "GATEWAY_DATA_KEY_OLD"
TOKEN = r"[A-Za-z0-9_]{8,255}"
NONCE = 12  # bytes, new and random for every record that is written
logger = logging.getLogger("gateway")

_SCHEMA = """CREATE TABLE IF NOT EXISTS connections (
  org_id TEXT NOT NULL,
  app TEXT NOT NULL,
  key_id TEXT NOT NULL,
  token BLOB NOT NULL,
  repos TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (org_id, app)
)"""


def is_repo(name: str) -> bool:
    owner, _, repo = name.partition("/")
    return bool(re.fullmatch(github.OWNER, owner) and re.fullmatch(github.REPO, repo))


def read_keys() -> tuple[dict[str, AESGCM], list[str]]:
    """The keys from the environment by their id, the one for new records first. And what is wrong with them, never their value."""
    keys, problems = {}, []
    others = {os.environ.get(name, "").strip().lower() for name in ("GATEWAY_PASS_SECRET", "JWT_SECRET", "GITHUB_TOKEN")}
    for name in (KEY, OLD_KEY):
        text = os.environ.get(name, "").strip().lower()
        if not text and name == OLD_KEY:
            continue
        key = bytes.fromhex(text) if re.fullmatch(r"[0-9a-f]{64}", text) else b""
        if len(set(key)) < 16:  # 32 random bytes practically never repeat that much
            problems.append(f"{name} must be 64 random hex characters, made with: openssl rand -hex 32")
        elif text in others:
            problems.append(f"{name} must not be the same as another secret.")
        elif (key_id := hashlib.sha256(b"one-mcp-gateway key id" + key).hexdigest()[:16]) in keys:
            problems.append(f"{OLD_KEY} must not be the same as {KEY}.")
        else:
            keys[key_id] = AESGCM(key)
    return keys, problems


def _bound_to(org_id: str, app: str, key_id: str, repos: str) -> bytes:
    """Part of the seal of a record: with another company, app or list of repos it does not open."""
    return json.dumps(["connection-1", org_id, app, key_id, repos]).encode()


def _version(sealed: bytes | str | None) -> str | None:
    """Another one after every change, because each record is sealed with a new nonce. It tells nothing about the token."""
    return None if sealed is None else hashlib.sha256(sealed.encode() if isinstance(sealed, str) else sealed).hexdigest()[:16]


def _names(repos: str) -> list[str]:
    """Of a record that may be damaged."""
    try:
        return [name for name in json.loads(repos) if is_repo(name)]
    except (ValueError, TypeError, AttributeError):
        return []


class Store:
    """The connections of all companies. Nothing is kept in memory, so a change by a command counts from the next request on."""

    def __init__(self, path: Path, keys: dict[str, AESGCM]):
        self.path, self._keys = path, keys
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        with self._db() as db:
            db.execute(_SCHEMA)

    @contextmanager
    def _db(self):
        # rw: a file that is gone is an error, not an empty database.
        with closing(sqlite3.connect(f"{self.path.absolute().as_uri()}?mode=rw", uri=True)) as db:
            db.text_factory = lambda raw: raw.decode(errors="replace")  # one damaged record must not stop the reading of the others
            db.execute("PRAGMA journal_mode = DELETE")  # no side file stays behind
            db.execute("PRAGMA secure_delete = ON")  # what is deleted or replaced is overwritten with zeros
            with db:
                yield db

    def _seal(self, org_id: str, app: str, token: str, repos: str) -> tuple[str, bytes]:
        key_id, cipher = next(iter(self._keys.items()))
        nonce = os.urandom(NONCE)
        return key_id, nonce + cipher.encrypt(nonce, token.encode(), _bound_to(org_id, app, key_id, repos))

    def _open(self, org_id: str, app: str, key_id: str, sealed: bytes, repos: str) -> str | None:
        try:
            return self._keys[key_id].decrypt(sealed[:NONCE], sealed[NONCE:], _bound_to(org_id, app, key_id, repos)).decode()
        except (KeyError, InvalidTag, ValueError, TypeError) as e:
            logger.warning("The %s connection of company %s cannot be read (%s)", app, org_id, type(e).__name__)
            return None

    def connection(self, org_id: str, app: str) -> Connection | None:
        """With all repos of the company."""
        try:
            with self._db() as db:
                row = db.execute("SELECT key_id, token, repos FROM connections WHERE org_id = ? AND app = ?", (org_id, app)).fetchone()
        except sqlite3.Error as e:
            logger.warning("The connections cannot be read (%s)", type(e).__name__)
            raise GatewayError("APP_ERROR", "The gateway could not read its connections.", True) from None
        token = self._open(org_id, app, *row) if row else None
        return Connection(token, frozenset(json.loads(row[2]))) if token else None

    def load(self, caller: Caller, app: str) -> Connection | None:
        """The connection of the caller's company, with only the repos that the pass allows too."""
        found = self.connection(caller.org_id, app)
        return Connection(found.token, caller.repos & found.repos) if found else None

    def status(self, org_id: str, app: str) -> dict:
        """What an admin may see. Never the token."""
        with self._db() as db:
            row = db.execute("SELECT key_id, token, repos, updated_at FROM connections WHERE org_id = ? AND app = ?", (org_id, app)).fetchone()
        if row is None:
            return {"status": "not_connected", "repos": [], "updatedAt": None, "version": None}
        *record, updated = row
        return {"status": "connected" if self._open(org_id, app, *record) else "unreadable", "repos": _names(record[2]),
                "updatedAt": updated, "version": _version(record[1])}

    def add(self, org_id: str, app: str, token: str, repos: list[str]) -> None:
        """Saves the connection, in place of an earlier one."""
        with self._db() as db:
            self._write(db, org_id, app, token, repos)

    def _write(self, db: sqlite3.Connection, org_id: str, app: str, token: str, repos: list[str]) -> None:
        listed = json.dumps(sorted({r.lower() for r in repos}))
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.execute("INSERT INTO connections VALUES (?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET key_id = excluded.key_id, token = excluded.token, "
                   "repos = excluded.repos, updated_at = excluded.updated_at", (org_id, app, *self._seal(org_id, app, token, listed), listed, now, now))

    def replace(self, org_id: str, app: str, repos: list[str], version: str | None, token: str | None = None) -> list[str]:
        """Saves only if the connection still has this version, None for no connection. So of two people who change it at the same time,
        one is told. Without a token the stored one stays. Returns the repos from before."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")  # nobody else writes between the check and the change
            row = db.execute("SELECT key_id, token, repos FROM connections WHERE org_id = ? AND app = ?", (org_id, app)).fetchone()
            if _version(row and row[1]) != version:
                raise GatewayError("CHANGED", "The connection was changed in the meantime. Nothing was saved.")
            token = token or (self._open(org_id, app, *row) if row else None)
            if token is None:
                raise GatewayError("NOT_CONNECTED", f"{app} is not connected for this company.")
            self._write(db, org_id, app, token, repos)
            return _names(row[2]) if row else []

    def rows(self) -> list[tuple]:
        """Everything but the tokens."""
        with self._db() as db:
            return db.execute("SELECT org_id, app, key_id, repos, created_at, updated_at FROM connections ORDER BY org_id, app").fetchall()

    def remove(self, org_id: str, app: str | None = None) -> list[list[str]]:
        """Returns the repos of each connection that was removed."""
        with self._db() as db:
            return [_names(repos) for repos, in db.execute("DELETE FROM connections WHERE org_id = ? AND app = coalesce(?, app) RETURNING repos", (org_id, app)).fetchall()]

    def change_key(self) -> tuple[int, int]:
        """Encrypts again what is not under the first key. Each record is one transaction: stopped halfway, every record is whole, under the
        old or the new key, and a second run does the rest. Returns how many were changed and how many are left."""
        current, changed = next(iter(self._keys)), 0
        with self._db() as db:
            old = db.execute("SELECT org_id, app, key_id, token, repos FROM connections WHERE key_id <> ?", (current,)).fetchall()
        for org_id, app, key_id, sealed, repos in old:
            token = self._open(org_id, app, key_id, sealed, repos)
            if token is None:
                continue
            with self._db() as db:  # only if nobody replaced or removed it since
                changed += db.execute("UPDATE connections SET key_id = ?, token = ? WHERE org_id = ? AND app = ? AND token = ?",
                                      (*self._seal(org_id, app, token, repos), org_id, app, sealed)).rowcount
        return changed, sum(row[2] != current for row in self.rows())


def store_path() -> Path:
    custom = os.environ.get("GATEWAY_DB", "").strip()
    return Path(custom) if custom else core.private_home() / "connections.db"


def _company(text: str) -> str:
    if not re.fullmatch(ID, text):
        raise argparse.ArgumentTypeError("the company id has up to 64 letters, digits, - or _")
    return text


def _ask_for_token() -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)  # else it would go on and show what is typed
        try:
            token = getpass.getpass("GitHub token (it stays hidden): ").strip()
        except (getpass.GetPassWarning, EOFError):
            raise SystemExit("The token can only be typed in a terminal, where it stays hidden.") from None
    if not re.fullmatch(TOKEN, token):
        raise SystemExit("This is not a GitHub token. Nothing was saved.")
    return token


def main() -> None:
    parser = argparse.ArgumentParser(prog="connections.py", description="The connections of the companies that use the hosted gateway.")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("add", help="connect a company, or replace its connection; asks for the token")
    p.add_argument("company", type=_company)
    p.add_argument("app", choices=APPS)
    p.add_argument("repos", nargs="+", metavar="owner/name")
    commands.add_parser("list", help="show all connections, without the tokens")
    p = commands.add_parser("disconnect", help="remove one connection of a company")
    p.add_argument("company", type=_company)
    p.add_argument("app", choices=APPS)
    p = commands.add_parser("delete-company", help="remove all connections and log entries of a company")
    p.add_argument("company", type=_company)
    commands.add_parser("change-key", help=f"encrypt everything again with {KEY}; {OLD_KEY} holds the key from before")
    a = parser.parse_args()

    keys = {}
    if a.command in ("add", "change-key"):  # the others work without a key, also when it is lost
        keys, problems = read_keys()
        if problems:
            raise SystemExit("\n".join(problems))
    if a.command == "add" and not all(map(is_repo, a.repos)):
        raise SystemExit("Write each repo as owner/name. The token is not an argument, it is asked for.")  # never repeats what was typed
    store = Store(store_path(), keys)

    if a.command == "add":
        store.add(a.company, a.app, _ask_for_token(), a.repos)
        print(f"Saved. {a.company} can use {a.app} with {', '.join(sorted({r.lower() for r in a.repos}))}.")
    elif a.command == "list":
        for org_id, app, key_id, repos, created, updated in store.rows():
            print(f"{org_id}  {app}  {repos}  added {created}  changed {updated}  key {key_id}")
    elif a.command == "disconnect":
        if not store.remove(a.company, a.app):
            raise SystemExit(f"{a.company} has no {a.app} connection.")
        print(f"Removed. Also delete the token on {a.app}, so that no copy of it works.")
    elif a.command == "delete-company":
        print(f"Removed {len(store.remove(a.company))} connections and {core.forget_company(a.company)} log entries of {a.company}.")
    else:
        changed, left = store.change_key()
        print(f"Changed: {changed}. Not under the new key: {left}.")
        if left:
            raise SystemExit(f"Keep {OLD_KEY}. Run this again, or connect the companies named above again.")
        print(f"You can remove {OLD_KEY} now.")


if __name__ == "__main__":
    try:
        main()
    except sqlite3.Error as e:
        raise SystemExit(f"The database could not be used ({type(e).__name__}). Try again.") from None
