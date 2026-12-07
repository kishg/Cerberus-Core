"""NHTSA recalls for the VIN (cerberus.recalls): decoding, model spellings,
merging, failure isolation, and what the Chassis tab gets.

All VINs and recalls here are made up."""

from __future__ import annotations

import json
import sqlite3
import urllib.error

import pytest

from cerberus import config as cfg_mod
from cerberus import recalls
from cerberus.ui import api

VIN = "1ABCD23EFGH456789"
UA = "test-agent"

DECODED = {"Results": [{"Make": "EXAMPLE", "Model": "Hauler", "ModelYear": "2022", "Series": "2500"}]}


def _recall(campaign, date, model="HAULER 2500", **kw):
    return {"NHTSACampaignNumber": campaign, "ReportReceivedDate": date, "Component": "BRAKES",
            "Summary": "s", "Consequence": "c", "Remedy": "r", "Model": model, **kw}


class _Resp:
    def __init__(self, payload): self._p = payload
    def read(self): return json.dumps(self._p).encode()
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _serve(monkeypatch, by_model, decoded=DECODED, seen=None):
    def urlopen(req, timeout=None):
        url = req.full_url
        if seen is not None:
            seen.append(url)
        if "DecodeVinValues" in url:
            return _Resp(decoded)
        model = urllib.parse.unquote(url.split("model=")[1].split("&")[0])
        return _Resp({"results": by_model.get(model, [])})
    monkeypatch.setattr(recalls.urllib.request, "urlopen", urlopen)


import urllib.parse  # noqa: E402


def test_normalize_vin():
    assert recalls.normalize_vin(" 1abcd-23efgh 456789 ") == VIN
    assert recalls.normalize_vin("1ABCD23EFGH45678") is None          # 16 characters
    assert recalls.normalize_vin("1ABCD23EFGH45678O") is None         # O is never in a VIN
    assert recalls.normalize_vin(None) is None


def test_model_spellings_most_specific_first():
    assert recalls.model_names({"model": "HAULER", "series": "2500"}) == ["HAULER 2500", "HAULER"]
    assert recalls.model_names({"model": "HAULER", "series": "2500 HD"}) == \
        ["HAULER 2500 HD", "HAULER 2500", "HAULER"]
    assert recalls.model_names({"model": "HAULER", "series": ""}) == ["HAULER"]


def test_check_merges_spellings_by_campaign_newest_first(monkeypatch):
    seen = []
    _serve(monkeypatch, {"HAULER 2500": [_recall("22V000001", "21/10/2022"), _recall("23V000002", "05/03/2023")],
                         "HAULER": [_recall("22V000001", "21/10/2022", model="HAULER")]}, seen=seen)
    r = recalls.check(VIN, UA, now=1000)
    assert r["error"] is None and r["ok_ts"] == 1000
    assert [x["campaign"] for x in r["recalls"]] == ["23V000002", "22V000001"]
    assert r["recalls"][0]["date"] == "2023-03-05"                     # NHTSA writes DD/MM/YYYY
    assert r["vehicle"] == {"make": "EXAMPLE", "model": "HAULER", "year": 2022, "series": "2500"}
    assert r["matched_models"] == ["HAULER 2500", "HAULER"]
    assert all(x["first_seen"] is None for x in r["recalls"])          # the first list is the baseline
    assert all(VIN in u for u in seen if "DecodeVinValues" in u)


def test_a_new_campaign_gets_first_seen(monkeypatch):
    _serve(monkeypatch, {"HAULER 2500": [_recall("22V000001", "21/10/2022")]})
    first = recalls.check(VIN, UA, now=1000)
    _serve(monkeypatch, {"HAULER 2500": [_recall("22V000001", "21/10/2022"), _recall("24V000003", "01/02/2024")]})
    second = recalls.check(VIN, UA, previous=first, now=2000)
    by = {x["campaign"]: x["first_seen"] for x in second["recalls"]}
    assert by == {"24V000003": 2000, "22V000001": None}


def test_a_spelling_nhtsa_answers_with_400_is_empty(monkeypatch):
    """The recalls API answers a model it has no recalls for with HTTP 400."""
    def urlopen(req, timeout=None):
        url = req.full_url
        if "DecodeVinValues" in url:
            return _Resp(DECODED)
        if "model=HAULER&" in url:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)
        return _Resp({"results": [_recall("22V000001", "21/10/2022")]})
    monkeypatch.setattr(recalls.urllib.request, "urlopen", urlopen)
    r = recalls.check(VIN, UA, now=1)
    assert r["error"] is None and r["matched_models"] == ["HAULER 2500"]


def test_other_http_errors_count_as_a_failed_check(monkeypatch):
    def urlopen(req, timeout=None):
        if "DecodeVinValues" in req.full_url:
            return _Resp(DECODED)
        raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, None)
    monkeypatch.setattr(recalls.urllib.request, "urlopen", urlopen)
    assert recalls.check(VIN, UA, now=1)["error"]


def test_park_flags(monkeypatch):
    _serve(monkeypatch, {"HAULER 2500": [_recall("22V000001", "21/10/2022", parkIt=True, parkOutSide=False)]})
    x = recalls.check(VIN, UA, now=1)["recalls"][0]
    assert x["park_it"] is True and x["park_outside"] is False


def test_network_failure_keeps_the_last_good_list(monkeypatch):
    _serve(monkeypatch, {"HAULER 2500": [_recall("22V000001", "21/10/2022")]})
    good = recalls.check(VIN, UA, now=1000)

    def down(req, timeout=None):
        raise urllib.error.URLError("no route")
    monkeypatch.setattr(recalls.urllib.request, "urlopen", down)
    r = recalls.check(VIN, UA, previous=good, now=5000)
    assert r["error"] and r["checked_ts"] == 5000 and r["ok_ts"] == 1000
    assert [x["campaign"] for x in r["recalls"]] == ["22V000001"]


def test_failure_with_a_different_previous_vin_starts_empty(monkeypatch):
    def down(req, timeout=None):
        raise TimeoutError()
    monkeypatch.setattr(recalls.urllib.request, "urlopen", down)
    r = recalls.check(VIN, UA, previous={"vin": "2ABCD23EFGH456789", "recalls": [{"campaign": "x"}]}, now=1)
    assert r["recalls"] == [] and r["vin"] == VIN and r["error"]


def test_undecodable_vin(monkeypatch):
    _serve(monkeypatch, {}, decoded={"Results": [{"Make": "", "Model": "", "ModelYear": ""}]})
    r = recalls.check(VIN, UA, now=1)
    assert r["vehicle"] is None and "decode" in r["error"]


def test_due():
    assert recalls.due(None, VIN, 100)
    ok = {"vin": VIN, "checked_ts": 1000, "error": None}
    assert not recalls.due(ok, VIN, 1000 + recalls.INTERVAL_S - 1)
    assert recalls.due(ok, VIN, 1000 + recalls.INTERVAL_S)
    assert recalls.due(ok, "2ABCD23EFGH456789", 1001)                 # a new VIN checks straight away
    failed = {**ok, "error": "down"}
    assert recalls.due(failed, VIN, 1000 + recalls.RETRY_S)


def test_view():
    assert recalls.view({"vin": VIN}, None) is None
    v = recalls.view(None, VIN)
    assert v["vin_page"] == recalls.VIN_PAGE and v["vin"] == VIN and v["recalls"] == [] and v["checked_ts"] is None
    stale = recalls.view({"vin": "2ABCD23EFGH456789", "recalls": [{"campaign": "x"}], "checked_ts": 5}, VIN)
    assert stale["recalls"] == [] and stale["checked_ts"] is None


def _raw(vehicle):
    raw = {"mqtt": {"host": "x"}, "storage": {"sqlite_path": "x.db"}, "packs": {}, "weather": {"enabled": False}}
    if vehicle is not None:
        raw["vehicle"] = vehicle
    return raw


def test_config_vin():
    assert cfg_mod._parse_vehicle(_raw(None)) == cfg_mod.VehicleConfig()
    v = cfg_mod._parse_vehicle(_raw({"vin": "1abcd23efgh456789"}))
    assert v.vin == VIN and v.recalls
    assert cfg_mod._parse_vehicle(_raw({"vin": ""})).vin is None
    with pytest.raises(cfg_mod.ConfigError):
        cfg_mod._parse_vehicle(_raw({"vin": "not a vin"}))
    assert cfg_mod._parse_vehicle(_raw({"vin": VIN, "recalls": False})).recalls is False


def test_chassis_view_carries_recalls():
    conn = sqlite3.connect(":memory:")
    from cerberus.db import SCHEMA
    conn.executescript(SCHEMA)
    stored = {"vin": VIN, "checked_ts": 10, "ok_ts": 10, "error": None,
              "vehicle": {"make": "EXAMPLE", "model": "HAULER", "year": 2022, "series": ""},
              "recalls": [{"campaign": "22V000001"}]}
    conn.execute("INSERT INTO kv(key, value) VALUES(?, ?)", (recalls.KV_KEY, json.dumps(stored)))
    out = api.chassis_view(conn, api.Context(vin=VIN), now=100)
    assert out["recalls"]["recalls"] == [{"campaign": "22V000001", "marked_ts": None}]
    assert api.chassis_view(conn, api.Context(), now=100)["recalls"] is None


# --- marking recalls checked ------------------------------------------------------------

def test_marks_are_per_vin_and_undoable(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("")
    assert recalls.read_checks(cfg, VIN) == {}
    assert recalls.set_checked(cfg, VIN, ["22v000001", "23V000002"], True, now=100) == \
        {"22V000001": 100, "23V000002": 100}
    recalls.set_checked(cfg, VIN, ["22V000001"], True, now=200)          # keeps the first mark
    assert recalls.read_checks(cfg, VIN)["22V000001"] == 100
    recalls.set_checked(cfg, VIN, ["23V000002"], False, now=300)
    assert recalls.read_checks(cfg, VIN) == {"22V000001": 100}
    assert recalls.read_checks(cfg, "2ABCD23EFGH456789") == {}           # another VIN's marks
    assert (recalls.checks_path(cfg).stat().st_mode & 0o777) == 0o600
    with pytest.raises(ValueError):
        recalls.set_checked(cfg, VIN, [], True)
    with pytest.raises(ValueError):
        recalls.set_checked(cfg, VIN, ["../etc"], True)


def test_damaged_marks_file_is_no_marks(tmp_path):
    cfg = tmp_path / "config.yaml"
    recalls.checks_path(cfg).write_text("{not json")
    assert recalls.read_checks(cfg, VIN) == {}


def test_view_carries_marks():
    stored = {"vin": VIN, "checked_ts": 1, "ok_ts": 1,
              "recalls": [{"campaign": "22V000001"}, {"campaign": "23V000002"}]}
    v = recalls.view(stored, VIN, {"22V000001": 50})
    assert [x["marked_ts"] for x in v["recalls"]] == [50, None] and v["unchecked"] == 1


def test_marking_through_the_api(tmp_path):
    import http.client
    import shutil
    import threading
    from pathlib import Path
    from cerberus.db import Db
    from cerberus.ui import auth
    from cerberus.ui.server import App, serve

    cfg = tmp_path / "config.yaml"
    shutil.copy(Path(__file__).resolve().parents[1] / "config.yaml", cfg)
    (tmp_path / "setup.yaml").write_text(f"vehicle:\n  vin: {VIN}\n")
    db = Db(str(tmp_path / "s.db"))
    db.set_kv(recalls.KV_KEY, json.dumps({"vin": VIN, "checked_ts": 1, "ok_ts": 1, "error": None,
                                          "vehicle": None, "recalls": [{"campaign": "22V000001"}]}))
    httpd = serve(App.from_config(str(cfg), db._path), "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def post(body, token=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("POST", "/api/v1/recalls/checked", body=json.dumps(body),
                  headers={"Content-Type": "application/json",
                           **({"Authorization": f"Bearer {token}"} if token else {})})
        r = c.getresponse()
        return r.status, json.loads(r.read())

    def chassis():
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/v1/chassis")
        return json.loads(c.getresponse().read())["recalls"]

    try:
        assert post({"campaigns": ["22V000001"]})[0] == 401
        auth.set_pin(cfg, "2468")
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("POST", "/api/v1/auth/login", body=json.dumps({"pin": "2468"}),
                  headers={"Content-Type": "application/json"})
        tok = json.loads(c.getresponse().read())["token"]
        assert post({"campaigns": "22V000001"}, tok)[0] == 400
        assert post({"campaigns": ["22V000001"], "checked": True}, tok)[0] == 200
        r = chassis()
        assert r["recalls"][0]["marked_ts"] and r["unchecked"] == 0
        assert post({"campaigns": ["22V000001"], "checked": False}, tok)[0] == 200
        assert chassis()["unchecked"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
