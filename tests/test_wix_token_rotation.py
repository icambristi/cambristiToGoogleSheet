import datetime
import os
import stat
from unittest.mock import MagicMock

import getSecrets
import pytest
import yaml

import wix_token_rotation as rot

TODAY = datetime.date(2026, 12, 11)


class FakeWix:
    """In-memory WIX secrets endpoint accepting current and previous token."""

    def __init__(self, current, previous=None):
        self.store = {rot.CURRENT_KEY: current, rot.PREVIOUS_KEY: previous}
        self.fail_put = set()

    def _auth(self, headers):
        return headers["auth"] in (self.store[rot.CURRENT_KEY], self.store[rot.PREVIOUS_KEY])

    def get(self, url, headers, **_):
        name = url.rsplit("/", 1)[1]
        if not self._auth(headers) or name not in self.store:
            return MagicMock(status_code=403 if not self._auth(headers) else 404)
        return MagicMock(status_code=200, json=lambda: {"value": self.store[name]})

    def put(self, url, headers, json, **_):
        if not self._auth(headers) or json["name"] in self.fail_put:
            return MagicMock(status_code=500)
        self.store[json["name"]] = json["value"]
        return MagicMock(status_code=200)


@pytest.fixture
def vault(tmp_path, monkeypatch):
    def make(wix_cfg, server):
        cfg = {"wixAPI": {"url": "https://x.test", "uri": "/_functions/secrets", **wix_cfg}}
        path = tmp_path / "vault.yml"
        path.write_text(yaml.safe_dump(cfg))
        os.chmod(path, 0o644)
        monkeypatch.setattr(getSecrets, "_home", str(tmp_path))
        monkeypatch.setattr(getSecrets, "_config_file", "vault.yml")
        monkeypatch.setattr(getSecrets, "_config", yaml.safe_load(path.read_text()))
        monkeypatch.setattr(rot.requests, "get", server.get)
        monkeypatch.setattr(rot.requests, "put", server.put)
        return path
    return make


def _load(path):
    return yaml.safe_load(path.read_text())["wixAPI"]


EXPIRED = "2026-12-01.expiredrandom"
VALID = "2026-12-20.validrandom"


def test_token_expiry_parsing():
    assert rot.token_expiry("2027-01-10.abc") == datetime.date(2027, 1, 10)
    assert rot.token_expiry("abc-def_ghi") is None
    assert rot.token_expiry("notadate.abc") is None
    token = rot.make_token(datetime.date(2027, 1, 10))
    assert token.startswith("2027-01-10.") and len(token) >= 50
    assert rot.token_expiry(token) == datetime.date(2027, 1, 10)


def test_rotates_when_expired(vault):
    server = FakeWix(EXPIRED)
    path = vault({"token": EXPIRED, "tokenDuration": 30}, server)
    rot.ensure_valid_token(TODAY)
    w = _load(path)
    assert w["token"].startswith("2027-01-10.")
    assert "tokenExpires" not in w
    assert server.store[rot.CURRENT_KEY] == w["token"]
    assert server.store[rot.PREVIOUS_KEY] == EXPIRED
    assert getSecrets._config["wixAPI"]["token"] == w["token"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_rotates_on_expiry_day(vault):
    token = "2026-12-11.random"
    server = FakeWix(token)
    path = vault({"token": token, "tokenDuration": 30}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"].startswith("2027-01-10.")


def test_rotates_legacy_token_without_date(vault):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": 10}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"].startswith("2026-12-21.")


def test_no_rotation_before_expiry(vault):
    server = FakeWix(VALID)
    path = vault({"token": VALID, "tokenDuration": 30}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == VALID
    assert server.store[rot.PREVIOUS_KEY] is None


def test_non_rotator_never_rotates(vault):
    server = FakeWix("old")
    path = vault({"token": "old"}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == "old"


def test_non_rotator_syncs_new_token(vault):
    server = FakeWix(VALID, previous=EXPIRED)
    path = vault({"token": EXPIRED}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == VALID
    assert getSecrets._config["wixAPI"]["token"] == VALID


def test_drops_legacy_token_expires_key(vault):
    server = FakeWix(VALID)
    path = vault({"token": VALID, "tokenExpires": "2026-12-20"}, server)
    rot.ensure_valid_token(TODAY)
    assert "tokenExpires" not in _load(path)


def test_failed_current_put_keeps_old_token(vault):
    server = FakeWix("old")
    server.fail_put.add(rot.CURRENT_KEY)
    path = vault({"token": "old", "tokenDuration": 30}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == "old"
    assert server.store[rot.CURRENT_KEY] == "old"


def test_crash_after_remote_update_self_heals(vault, monkeypatch):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": 30}, server)
    monkeypatch.setattr(rot, "_save_local", MagicMock(side_effect=OSError("disk full")))
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == "old"  # local untouched, old is now "previous"
    monkeypatch.undo()
    vault({"token": "old", "tokenDuration": 30}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == server.store[rot.CURRENT_KEY]


def test_token_never_logged(vault, caplog):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": 30}, server)
    caplog.set_level("DEBUG")
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] not in caplog.text
    assert "old" not in caplog.text


def test_unreachable_endpoint_is_not_fatal(vault, monkeypatch):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": 30}, server)
    monkeypatch.setattr(rot.requests, "get", MagicMock(side_effect=rot.requests.ConnectionError("down")))
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == "old"


def test_invalid_token_duration_is_not_fatal(vault):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": "thirty"}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == "old"


def test_current_token_follows_rotation(vault):
    server = FakeWix(EXPIRED)
    vault({"token": EXPIRED, "tokenDuration": 30}, server)
    rot.ensure_valid_token(TODAY)
    assert rot.current_token() == server.store[rot.CURRENT_KEY]
