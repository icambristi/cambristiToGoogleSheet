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

    def __init__(self, current, previous=None, expires=None):
        self.store = {rot.CURRENT_KEY: current, rot.PREVIOUS_KEY: previous}
        if expires:
            self.store[rot.EXPIRES_KEY] = expires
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


def test_rotates_when_expired(vault):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": 30, "tokenExpires": "2026-12-01"}, server)
    rot.ensure_valid_token(TODAY)
    w = _load(path)
    assert w["token"] not in ("old",) and len(w["token"]) >= 40
    assert w["tokenExpires"] == "2027-01-10"
    assert server.store[rot.CURRENT_KEY] == w["token"]
    assert server.store[rot.PREVIOUS_KEY] == "old"
    assert server.store[rot.EXPIRES_KEY] == "2027-01-10"
    assert getSecrets._config["wixAPI"]["token"] == w["token"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_rotates_when_no_expiry_known(vault):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": 10}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] != "old"


def test_no_rotation_before_expiry(vault):
    server = FakeWix("old")
    path = vault({"token": "old", "tokenDuration": 30, "tokenExpires": "2026-12-20"}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == "old"
    assert server.store[rot.PREVIOUS_KEY] is None


def test_non_rotator_never_rotates(vault):
    server = FakeWix("old")
    path = vault({"token": "old"}, server)
    rot.ensure_valid_token(TODAY)
    assert _load(path)["token"] == "old"


def test_non_rotator_syncs_new_token(vault):
    server = FakeWix("new", previous="old", expires="2027-01-10")
    path = vault({"token": "old"}, server)
    rot.ensure_valid_token(TODAY)
    w = _load(path)
    assert w["token"] == "new"
    assert w["tokenExpires"] == "2027-01-10"
    assert getSecrets._config["wixAPI"]["token"] == "new"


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
