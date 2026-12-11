"""
Rotation of the WIX API token stored in vault.yml under wixAPI:token.

Remote layout (WIX secrets, reached through wixAPI:url + wixAPI:uri):
    dbMembersToken         current token
    dbMembersToken2        previous token (endpoint accepts it only to read dbMembersToken)

Token format: "<YYYY-MM-DD>.<random>", the ISO expiry date followed by a dot
and secrets.token_urlsafe(32) (which never contains a dot). The endpoint
compares the whole token for equality, so the date cannot be altered without
invalidating the token; it can enforce expiry by parsing the prefix.
A token without a date prefix (legacy) counts as expired.

Several clients may share one token (e.g. laptop and Docker host). Only a
client whose vault.yml holds wixAPI:tokenDuration (days) rotates the token;
every client syncs: if the remote current token differs from the local one,
the local one is replaced. A non-rotating client must therefore run at least
once per rotation period, otherwise its token falls out of the
current/previous window and must be copied by hand.

The token value is never logged.
"""
import datetime
import fcntl
import logging
import os
import secrets
import tempfile
from os.path import join

import certifi
import getSecrets
import requests
import yaml

CURRENT_KEY = "dbMembersToken"
PREVIOUS_KEY = "dbMembersToken2"
TIMEOUT = 30

log = logging.getLogger(__name__)


class TokenRotationError(Exception):
    pass


def _vault_path() -> str:
    return join(str(getSecrets._home), getSecrets._config_file)


def _wix(cfg: dict) -> dict:
    return cfg["wixAPI"]


def _get_remote(cfg: dict, token: str, name: str):
    w = _wix(cfg)
    resp = requests.get(f"{w['url']}{w['uri']}/{name}", headers={"auth": token},
                        verify=certifi.where(), timeout=TIMEOUT)
    if resp.status_code != 200:
        raise TokenRotationError(f"GET {name} failed with HTTP {resp.status_code}")
    return resp.json()["value"]


def _put_remote(cfg: dict, token: str, name: str, value: str) -> None:
    w = _wix(cfg)
    resp = requests.put(f"{w['url']}{w['uri']}", headers={"auth": token},
                        json={"name": name, "value": value},
                        verify=certifi.where(), timeout=TIMEOUT)
    if resp.status_code != 200:
        raise TokenRotationError(f"PUT {name} failed with HTTP {resp.status_code}")


def _save_local(cfg: dict, path: str) -> None:
    """Write vault.yml atomically with mode 600."""
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".vault-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(cfg, f, sort_keys=False)
        os.replace(tmp, path)
        _apply_in_memory(cfg)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _load_local(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def _apply_in_memory(cfg: dict) -> None:
    """Keep getSecrets' cached config in step with the file."""
    getSecrets._config["wixAPI"]["token"] = cfg["wixAPI"]["token"]


def current_token() -> str:
    """The WIX API token in use, after any sync or rotation of this run."""
    return getSecrets._config["wixAPI"]["token"]


def make_token(expires: datetime.date) -> str:
    return f"{expires.isoformat()}.{secrets.token_urlsafe(32)}"


def token_expiry(token: str) -> datetime.date | None:
    """Expiry date embedded in the token, or None for a legacy token."""
    prefix, sep, _ = token.partition(".")
    if not sep:
        return None
    try:
        return datetime.date.fromisoformat(prefix)
    except ValueError:
        return None


def _is_expired(token: str, today: datetime.date) -> bool:
    expires = token_expiry(token)
    return expires is None or today >= expires


def _sync(cfg: dict, path: str) -> bool:
    """Adopt the remote current token if another client rotated it."""
    local = cfg["wixAPI"]["token"]
    remote = _get_remote(cfg, local, CURRENT_KEY)
    if remote == local:
        return False
    cfg["wixAPI"]["token"] = remote
    _save_local(cfg, path)
    log.info("WIX token synced from remote")
    return True


def _rotate(cfg: dict, path: str, days: int, today: datetime.date) -> None:
    w = cfg["wixAPI"]
    old = w["token"]
    expires = today + datetime.timedelta(days=days)
    new = make_token(expires)

    # Order matters: the old token stays valid as previous until the very end,
    # so a crash at any point leaves the local file with a working token.
    _put_remote(cfg, old, PREVIOUS_KEY, old)
    _put_remote(cfg, old, CURRENT_KEY, new)
    if _get_remote(cfg, new, CURRENT_KEY) != new:
        raise TokenRotationError("new token verification failed")

    w["token"] = new
    _save_local(cfg, path)
    log.info(f"WIX token rotated, expires {expires.isoformat()}")


def ensure_valid_token(today: datetime.date | None = None) -> None:
    """
    Sync, then rotate if this client is the rotator (wixAPI:tokenDuration set)
    and the token is expired. Errors are logged, never raised: the run goes on
    with the token currently in vault.yml.
    """
    today = today or datetime.date.today()
    path = _vault_path()
    lock_path = join(os.path.dirname(path), ".vault.lock")
    try:
        with open(lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cfg = _load_local(path)
            if os.stat(path).st_mode & 0o077:
                os.chmod(path, 0o600)
            if cfg["wixAPI"].pop("tokenExpires", None) is not None:
                _save_local(cfg, path)  # drop key from the previous scheme
            _sync(cfg, path)
            days = cfg["wixAPI"].get("tokenDuration")
            if days and _is_expired(cfg["wixAPI"]["token"], today):
                _rotate(cfg, path, int(days), today)
    except (TokenRotationError, requests.RequestException, OSError, KeyError,
            ValueError, TypeError) as e:
        log.error(f"WIX token rotation skipped: {e}")
