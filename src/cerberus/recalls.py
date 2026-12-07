"""Safety recalls for the van's chassis, from NHTSA (US).

The owner enters the VIN in Settings. Once a day, when the box is online,
Cerberus asks NHTSA's vPIC service what the VIN is (make, model, model year),
then asks NHTSA's recalls API for every recall on that make, model and year.
The result is kept in the kv table under ``KV_KEY`` and shown on the Chassis
tab.

What this can and can't say
---------------------------
NHTSA's public recalls API lists recalls by make, model and year. It does not
say whether a recall applies to *this* VIN or whether a dealer has already
done it: that is only on NHTSA's own VIN look-up page, which has no API. So
the Chassis tab lists the model's recalls, shows the VIN to copy and links to
that page, and never claims a recall is open or done.

vPIC names a model one way ("Sprinter", series "2500") and the recalls data
another ("SPRINTER 2500"), so several spellings are asked and the answers
merged by campaign number.

Marking recalls checked
-----------------------
The owner looks the VIN up at NHTSA and marks the recalls checked on the card
(done, or not open on this van). The marks are owner state written by the UI,
so like the service log they live in a small file beside config.yaml
(``CHECKS_FILE``), never in the database, and cerberus.migrate carries them
over. A recall that appears after the owner's check stays unmarked.

Failure isolation is the same as weather: nothing here raises into the
collector's loop, and a failed check keeps the last good list.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

DECODE_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json"
RECALLS_URL = "https://api.nhtsa.gov/recalls/recallsByVehicle?make={make}&model={model}&modelYear={year}"
# NHTSA's recall search, where the owner types the VIN to see whether each recall is still open on
# it. It can't be linked per VIN: the page ignores a ?vin= in the address, and the search sits behind
# reCAPTCHA and asks the manufacturer, which sometimes answers with an error.
VIN_PAGE = "https://www.nhtsa.gov/recalls"

KV_KEY = "recalls.nhtsa"
INTERVAL_S = 86400
# After a failure, try again sooner than a day, but not every loop.
RETRY_S = 3600

CHECKS_FILE = ".cerberus-recalls.json"
MAX_CHECKS = 500
_CAMPAIGN = re.compile(r"^[0-9A-Z]{1,20}$")
# The UI server is threaded: one write at a time.
_lock = threading.Lock()

# 17 characters, no I, O or Q (ISO 3779).
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")


def normalize_vin(vin: str | None) -> str | None:
    """The VIN in capitals without spaces or dashes, or None if it isn't one."""
    if vin is None:
        return None
    v = re.sub(r"[\s-]", "", str(vin)).upper()
    return v if VIN_RE.match(v) else None


def _get_json(url: str, user_agent: str, timeout: int):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def decode_vin(vin: str, user_agent: str, timeout: int = 15) -> dict | None:
    """{"make", "model", "year", "series"} from vPIC, or None if vPIC can't
    name the make, model and year."""
    d = _get_json(DECODE_URL.format(vin=urllib.parse.quote(vin)), user_agent, timeout)
    r = (d.get("Results") or [{}])[0]
    make, model, year = (str(r.get(k) or "").strip() for k in ("Make", "Model", "ModelYear"))
    if not (make and model and year.isdigit()):
        return None
    return {"make": make.upper(), "model": model.upper(), "year": int(year),
            "series": str(r.get("Series") or "").strip().upper()}


def model_names(v: dict) -> list[str]:
    """The spellings of the model to ask the recalls API for, most specific first."""
    model, series = v["model"], v.get("series") or ""
    names = []
    if series:
        names.append(f"{model} {series}")
        first = series.split()[0]
        if first != series:
            names.append(f"{model} {first}")
    names.append(model)
    return list(dict.fromkeys(names))


def _recall(r: dict) -> dict:
    return {"campaign": str(r.get("NHTSACampaignNumber") or "").strip(),
            "date": _iso_date(r.get("ReportReceivedDate")),
            "component": str(r.get("Component") or "").strip(),
            "summary": str(r.get("Summary") or "").strip(),
            "consequence": str(r.get("Consequence") or "").strip(),
            "remedy": str(r.get("Remedy") or "").strip(),
            "model": str(r.get("Model") or "").strip(),
            "park_it": bool(r.get("parkIt")),
            "park_outside": bool(r.get("parkOutSide")),
            "over_the_air": bool(r.get("overTheAirUpdate"))}


def _iso_date(s) -> str | None:
    """NHTSA writes DD/MM/YYYY; the UI wants YYYY-MM-DD."""
    m = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", str(s or "").strip())
    return f"{m[3]}-{m[2]}-{m[1]}" if m else None


def recalls_for(v: dict, user_agent: str, timeout: int = 15) -> tuple[list[dict], list[str]]:
    """Every recall on the vehicle's make, model and year, newest first, and
    the model spellings that had any."""
    found: dict[str, dict] = {}
    matched = []
    for name in model_names(v):
        url = RECALLS_URL.format(make=urllib.parse.quote(v["make"]), model=urllib.parse.quote(name),
                                 year=v["year"])
        try:
            rows = _get_json(url, user_agent, timeout).get("results") or []
        except urllib.error.HTTPError as exc:
            # The recalls API answers a model it has no recalls for with 400 and Count 0.
            if exc.code != 400:
                raise
            rows = []
        if rows:
            matched.append(name)
        for r in rows:
            rec = _recall(r)
            if rec["campaign"]:
                found.setdefault(rec["campaign"], rec)
    return sorted(found.values(), key=lambda r: (r["date"] or "", r["campaign"]), reverse=True), matched


def check(vin: str, user_agent: str, previous: dict | None = None, now: int | None = None,
          timeout: int = 15) -> dict:
    """A fresh result for `vin`. On a network or data failure it returns the
    previous result (same VIN) with ``error`` set, so the list never empties
    because NHTSA was unreachable. Never raises."""
    now = int(time.time()) if now is None else now
    prev = previous if previous and previous.get("vin") == vin else None
    try:
        v = decode_vin(vin, user_agent, timeout)
        if v is None:
            return {"vin": vin, "checked_ts": now, "ok_ts": None, "vehicle": None, "recalls": [],
                    "matched_models": [], "error": "NHTSA couldn't decode this VIN. Check it in Settings."}
        recalls, matched = recalls_for(v, user_agent, timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, AttributeError) as exc:
        log.warning("recall check failed: %s", exc)
        out = dict(prev) if prev else {"vin": vin, "ok_ts": None, "vehicle": None, "recalls": [],
                                       "matched_models": []}
        out.update(checked_ts=now, error="Couldn't reach NHTSA. Cerberus tries again later.")
        return out
    first_seen = {r["campaign"]: r.get("first_seen") for r in (prev or {}).get("recalls", [])}
    for r in recalls:
        # The first check's list is the baseline, not news.
        r["first_seen"] = first_seen[r["campaign"]] if r["campaign"] in first_seen else (now if prev else None)
    return {"vin": vin, "checked_ts": now, "ok_ts": now, "vehicle": v, "recalls": recalls,
            "matched_models": matched, "error": None}


def due(result: dict | None, vin: str, now: int) -> bool:
    """Whether to check again: never checked, a different VIN, a day since the
    last good check, or an hour since a failed one."""
    if not result or result.get("vin") != vin:
        return True
    last = int(result.get("checked_ts") or 0)
    return now - last >= (RETRY_S if result.get("error") else INTERVAL_S)


def load(raw: str | None) -> dict | None:
    try:
        d = json.loads(raw) if raw else None
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def checks_path(config_path: str | Path) -> Path:
    return Path(config_path).with_name(CHECKS_FILE)


def read_checks(config_path: str | Path | None, vin: str | None) -> dict[str, int]:
    """{campaign: when the owner marked it checked} for this VIN. A missing or
    damaged file, or marks made for another VIN, are none."""
    if not config_path or not vin:
        return {}
    try:
        raw = json.loads(checks_path(config_path).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    marks = (raw.get("vins") or {}).get(vin) if isinstance(raw, dict) else None
    if not isinstance(marks, dict):
        return {}
    out = {}
    for c, ts in marks.items():
        try:
            out[str(c)] = int(ts)
        except (TypeError, ValueError):
            continue
    return out


def set_checked(config_path: str | Path, vin: str, campaigns, checked: bool,
                now: int | None = None) -> dict[str, int]:
    """Mark campaigns checked (or not) for this VIN; returns the VIN's marks.
    Raises ValueError for a malformed campaign list."""
    now = int(time.time()) if now is None else now
    if not isinstance(campaigns, list) or not campaigns:
        raise ValueError("say which recalls")
    names = [str(c).strip().upper() for c in campaigns]
    if any(not _CAMPAIGN.match(c) for c in names):
        raise ValueError("that isn't a campaign number")
    p = checks_path(config_path)
    with _lock:
        try:
            raw = json.loads(p.read_text())
            vins = raw.get("vins") if isinstance(raw, dict) and isinstance(raw.get("vins"), dict) else {}
        except (FileNotFoundError, ValueError):
            vins = {}
        marks = {c: ts for c, ts in (vins.get(vin) or {}).items()} if isinstance(vins.get(vin), dict) else {}
        for c in names:
            if checked:
                marks.setdefault(c, now)
            else:
                marks.pop(c, None)
        if len(marks) > MAX_CHECKS:
            raise ValueError("too many marks")
        vins[vin] = marks
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".recalls-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"vins": vins}, f, indent=1)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return marks


def view(result: dict | None, vin: str | None, checks: dict[str, int] | None = None) -> dict | None:
    """What the Chassis tab shows. None when no VIN is set. Each recall carries
    ``marked_ts``: when the owner marked it checked, or None."""
    if not vin:
        return None
    r = result if result and result.get("vin") == vin else None
    checks = checks or {}
    recalls = [{**x, "marked_ts": checks.get(x.get("campaign"))} for x in (r or {}).get("recalls", [])]
    return {"vin": vin, "vin_page": VIN_PAGE,
            "checked_ts": r and r.get("checked_ts"), "ok_ts": r and r.get("ok_ts"),
            "vehicle": r and r.get("vehicle"), "recalls": recalls,
            "unchecked": sum(1 for x in recalls if x["marked_ts"] is None),
            "error": r and r.get("error")}
