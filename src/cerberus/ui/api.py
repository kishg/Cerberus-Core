"""JSON views over the database for the UI (see cerberus.ui).

Every function takes a read-only sqlite3 connection: the UI never writes.
Bank series follow the same rules as the analysis code: a timestamp counts
only when every pack reported (pack_count), bank current is the sum of packs,
bank SoC and voltage are the mean of packs.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import tzinfo

from .. import findings as findings_mod
from .. import findings_log as findings_log_mod
from .. import recalls as recalls_mod
from .. import service_log
from ..detectors import KV_LAST_FULL_CHARGE
from ..live import KV_SNAPSHOT
from ..location import local

# Range -> (seconds back, bucket seconds). Buckets keep every range to a few
# hundred points, which is all a phone-width chart can show.
RANGES: dict[str, tuple[int | None, int]] = {
    "24h": (86400, 300),
    "7d": (7 * 86400, 1800),
    "30d": (30 * 86400, 7200),
    "all": (None, 86400),
}
# A snapshot older than this means the collector is not running.
SNAPSHOT_STALE_S = 60
# Data older than this is "not live" even if the collector is up (Cerbo off
# the network, packs out of BLE range).
LIVE_STALE_S = 180
# An RPM reading older than this means the engine is off (the OBD reader polls
# every 2 s while it runs and goes quiet when it stops).
ENGINE_STALE_S = 30
# Below this speed with the engine running, the van is idling.
IDLE_MPH = 2.0
# SoC is a coulomb count that only re-syncs at a true full charge; on this
# rig it drifted ~15 points in a few weeks (2026-10-21). Past this many days
# without one, the UI says the figure may read high.
SOC_TRUST_DAYS = findings_mod.Settings.soc_trust_days


@dataclass(frozen=True)
class Context:
    pack_count: int = 1
    capacity_ah: float | None = None
    tz: tzinfo | None = None
    tz_name: str | None = None
    path_limit_mohm: float = findings_mod.Settings.path_limit_mohm
    full_remind_days: float = findings_mod.Settings.full_remind_days
    def_low_pct: float = findings_mod.Settings.def_low_pct
    service_due_mi: float = findings_mod.Settings.service_due_mi
    temp_unit: str = findings_mod.Settings.temp_unit
    vin: str | None = None              # set with vehicle.recalls on: the Chassis tab's recalls

    def findings_settings(self) -> findings_mod.Settings:
        return findings_mod.Settings(tz=self.tz, path_limit_mohm=self.path_limit_mohm,
                                     full_remind_days=self.full_remind_days,
                                     def_low_pct=self.def_low_pct,
                                     service_due_mi=self.service_due_mi,
                                     temp_unit=self.temp_unit)


def _kv(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def soc_trust(last_full_ts: int | None, now: int) -> dict:
    if last_full_ts is None:
        return {"trusted": False, "days_since_full": None,
                "note": "No true full charge on record yet, so SoC may read high."}
    days = (now - last_full_ts) / 86400
    if days <= SOC_TRUST_DAYS:
        return {"trusted": True, "days_since_full": round(days, 1),
                "note": f"Last true full charge {days:.0f} days ago."}
    return {"trusted": False, "days_since_full": round(days, 1),
            "note": f"Last true full charge {days:.0f} days ago, so SoC may read high."}


def time_to_empty_h(soc: float | None, current: float | None,
                    capacity_ah: float | None) -> float | None:
    """Hours at the present draw until the bank is empty, or None when it is
    charging, idle, or the capacity is unknown."""
    if soc is None or current is None or not capacity_ah or current > -0.5:
        return None
    return round(soc / 100.0 * capacity_ah / -current, 1)


# Below this, a negative load estimate is pack-current rounding (the packs
# report in 0.25 A steps); beyond it, something charging the bank is unseen.
DC_LOADS_SLACK_A = 1.0
# ACR field1 while it joins chassis and house (3 idle, 1 ramping, 4 limit cut).
ACR_CONNECTED = 2


def dc_loads(snap: dict | None, engine_charging: bool) -> dict | None:
    """The house DC loads, worked out rather than measured: what solar and
    the inverter/charger put on the battery bus, less what the bank took.
    Catches what the AC figures never show (fridge, fans, a DC air
    conditioner). None without a bank; a null "a" with a reason when the
    sum can't be trusted."""
    bank = (snap or {}).get("bank")
    if not bank or bank.get("current") is None:
        return None
    if engine_charging:
        # The alternator's current into the bank isn't measured, so it
        # would read as load.
        return {"a": None, "reason": "engine"}
    solar_a = ((snap.get("solar") or {}).get("charge_a")) or 0.0
    ac = snap.get("ac")
    inverter_a = 0.0
    if ac:
        if ac.get("dc_current") is not None:
            inverter_a = ac["dc_current"]
        elif ac.get("inverter_state") not in (None, "off"):
            return {"a": None, "reason": "inverter"}
    a = solar_a + inverter_a - bank["current"]
    if a < -DC_LOADS_SLACK_A:
        return {"a": None, "reason": "unmeasured"}
    a = max(a, 0.0)
    return {"a": round(a, 1), "w": round(a * (bank.get("voltage") or 0.0)), "ts": bank.get("ts")}


def engine_charging(conn: sqlite3.Connection, now: int) -> bool:
    """Whether the alternator can be charging the house bank now: the ACR
    reports itself connected (field1 = 2, mapped on the 2026-11-06 drive), or
    OBD sees the engine turning."""
    row = conn.execute(
        "SELECT ts, field1 FROM acr_samples WHERE field1 IS NOT NULL "
        "ORDER BY ts DESC LIMIT 1").fetchone()
    if row and now - row[0] <= LIVE_STALE_S and row[1] == ACR_CONNECTED:
        return True
    rpm = _latest_obd(conn, "rpm")
    return bool(rpm and now - rpm[0] <= ENGINE_STALE_S and rpm[1] > 0)


def now_view(conn: sqlite3.Connection, ctx: Context, now: int | None = None,
             notes: list[dict] | None = None) -> dict:
    now = int(time.time()) if now is None else now
    raw = _kv(conn, KV_SNAPSHOT)
    snap = json.loads(raw) if raw else None
    collector_up = bool(snap) and now - snap.get("ts", 0) <= SNAPSHOT_STALE_S
    bank = (snap or {}).get("bank")
    live = bool(bank) and now - bank.get("ts", 0) <= LIVE_STALE_S
    last_full = _kv(conn, KV_LAST_FULL_CHARGE)
    open_ = [f for f in findings_mod.derive(conn, ctx.findings_settings(), now, notes)
             if f.status == findings_mod.OPEN]
    log = findings_log_mod.history(conn, notes or [])
    nums = {d["key"]: d.get("num") for d in numbered(open_, log)}
    out = {
        "now": now,
        "tz": ctx.tz_name,
        "temp_unit": ctx.temp_unit,
        "collector_up": collector_up,
        "cerbo_online": bool(snap and snap.get("cerbo_online")) and collector_up,
        "live": live,
        "snapshot": snap,
        "soc_trust": soc_trust(int(last_full) if last_full else None, now),
        "time_to_empty_h": None,
        "dc_loads": dc_loads(snap, engine_charging(conn, now)) if live else None,
        "cabin": None,
        "outside": None,

        # Open findings only, briefly; /api/findings has the full cards.
        # Ones the owner marked known are counted, not listed.
        "findings": [
            {**{k: f.as_dict()[k] for k in ("key", "severity", "title", "first_seen")},
             "num": nums.get(f.key)}
            for f in open_ if f.known is None
        ],
        "known_count": sum(f.known is not None for f in open_),
        # Cleared by the data, waiting for the owner to say what fixed them.
        "needs_note_count": sum(r["state"] == findings_log_mod.NEEDS_NOTE for r in log),
    }
    if bank:
        out["time_to_empty_h"] = time_to_empty_h(
            bank.get("soc"), bank.get("current"), bank.get("capacity_ah") or ctx.capacity_ah)
    row = conn.execute(
        "SELECT ts, air_temp_f, humidity_pct, source FROM cabin_samples "
        "ORDER BY ts DESC LIMIT 1").fetchone()
    if row:
        out["cabin"] = {"ts": row[0], "air_temp_f": row[1], "humidity_pct": row[2],
                        "source": row[3]}
    row = conn.execute(
        "SELECT ts, air_temp_f, humidity_pct FROM weather_samples "
        "ORDER BY ts DESC LIMIT 1").fetchone()
    if row:
        out["outside"] = {"ts": row[0], "air_temp_f": row[1], "humidity_pct": row[2]}
    return out


def _latest_obd(conn: sqlite3.Connection, name: str):
    return conn.execute(
        "SELECT ts, value FROM obd_samples WHERE name = ? AND value IS NOT NULL "
        "ORDER BY ts DESC LIMIT 1", (name,)).fetchone()


def _latest_vehicle(conn: sqlite3.Connection, name: str):
    return conn.execute(
        "SELECT ts, value FROM vehicle_samples WHERE name = ? AND value IS NOT NULL "
        "ORDER BY ts DESC LIMIT 1", (name,)).fetchone()


def _latest_level(conn: sqlite3.Connection, name: str):
    """(ts, value, source) from whichever is newer: the OBD reader (only while
    the engine runs) or an imported snapshot (cerberus.vehicle; also parked)."""
    cands = [(*r, src) for r, src in ((_latest_obd(conn, name), "obd"),
                                      (_latest_vehicle(conn, name), "import")) if r]
    return max(cands, key=lambda c: c[0]) if cands else None


def vehicle_view(conn: sqlite3.Connection, now: int) -> dict | None:
    """The chassis side: chassis battery voltage (from the ACR, which reads it
    every few seconds), engine state from OBD, and fuel, DEF and odometer from
    OBD or an imported snapshot, whichever is newer. None when the van reports
    none of it."""
    out: dict = {}
    row = conn.execute(
        "SELECT ts, chassis_v_cv, field7 FROM acr_samples "
        "WHERE chassis_v_cv IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
    if row and now - row[0] <= LIVE_STALE_S:
        # field7 = 1 while the ACR joins chassis and house (then both read the same).
        out["chassis"] = {"ts": row[0], "voltage": round(row[1] / 100.0, 2),
                          "linked": row[2] == 1}
    rpm = _latest_obd(conn, "rpm")
    if rpm:
        speed = _latest_obd(conn, "speed_mph")
        running = now - rpm[0] <= ENGINE_STALE_S and rpm[1] > 0
        state = "off"
        if running:
            state = "driving" if speed and speed[1] >= IDLE_MPH else "idling"
        out["engine"] = {"ts": rpm[0], "state": state, "rpm": rpm[1] if running else None,
                         "speed_mph": speed[1] if running and speed else None}
    for key, name in (("fuel", "fuel_level_pct"), ("def", "def_level_pct")):
        r = _latest_level(conn, name)
        if r:
            out[key] = {"ts": r[0], "pct": round(r[1], 0), "source": r[2]}
    r = _latest_level(conn, "odometer_mi")
    if r:
        out["odometer"] = {"ts": r[0], "mi": round(r[1]), "source": r[2]}
    r = _latest_vehicle(conn, "range_mi")
    if r and "fuel" in out:
        out["fuel"]["range_mi"] = round(r[1])
    return out or None


# Findings about the chassis rather than the house system: shown on the
# Chassis tab as well as Findings.
CHASSIS_FINDINGS = ("engine_faults", "def_low", "starter_battery", "tyre_pressure",
                    "service_due", "engine_light", "vehicle_fluids")
# starter_battery_state (cerberus.vehicle): Mercedes coding.
STARTER_LABEL = {0: "good", 4: "good to fair", 1: "fair", 3: "weak", 2: "poor"}
# An import refreshes its warnings every few minutes. One not refreshed for
# this long has stopped being sent (on this van the engine light never was),
# so the Chassis tab leaves it out rather than show a stale "off".
WARNING_STALE_S = 86400


def chassis_view(conn: sqlite3.Connection, ctx: Context, now: int | None = None,
                 notes: list[dict] | None = None,
                 service: list[dict] | None = None,
                 recall_checks: dict[str, int] | None = None) -> dict:
    """The Chassis tab: engine, chassis battery, fuel, DEF and odometer
    (vehicle_view), plus what an import adds (tyres, starter battery, fluid
    warnings, lock, service countdown), the chassis findings, the last few drives
    and the service log (cerberus.service_log: the owner's ``service`` items and
    the chassis's own events)."""
    now = int(time.time()) if now is None else now
    out: dict = {"now": now, "tz": ctx.tz_name, "temp_unit": ctx.temp_unit, "vehicle": vehicle_view(conn, now)}

    def latest(name):
        r = _latest_vehicle(conn, name)
        return None if r is None else {"ts": r[0], "value": r[1]}

    tyres = {pos: latest(f"tire_{pos}_psi") for pos in ("fl", "fr", "rl", "rr")}
    out["tyres"] = tyres if any(tyres.values()) else None
    if out["tyres"] is not None:
        w = latest("tire_warning")
        out["tyres"]["warning"] = None if w is None else bool(w["value"])
        for name, (_, _, med) in findings_mod.low_tyres(conn, now).items():
            tyre = tyres[name.split("_")[1]]
            if tyre is not None:
                tyre["low_from"] = med
    sb = latest("starter_battery_state")
    out["starter_battery"] = None if sb is None else {
        "ts": sb["ts"], "state": int(sb["value"]),
        "label": STARTER_LABEL.get(int(sb["value"]), "unknown")}
    warnings = {}
    for name in ("coolant_low", "brake_fluid_low", "washer_low", "engine_light"):
        r = latest(name)
        if r is not None and now - r["ts"] <= WARNING_STALE_S:
            warnings[name] = {"ts": r["ts"], "on": bool(r["value"])}
    out["warnings"] = warnings or None
    lock = latest("lock_state")
    out["lock_state"] = lock
    # Shown always, not only once service_due opens, so the countdown is visible.
    out["service_due"] = latest("service_due_mi")
    found = findings_mod.derive(conn, ctx.findings_settings(), now, notes)
    out["findings"] = [{k: f.as_dict()[k] for k in ("key", "severity", "status", "title", "first_seen")}
                       for f in found if f.key in CHASSIS_FINDINGS]
    drives = []
    for start, end, source, raw in conn.execute(
            "SELECT start_ts, end_ts, source, metrics FROM drives ORDER BY start_ts DESC LIMIT 8"):
        try:
            m = json.loads(raw) if raw else {}
        except ValueError:
            m = {}
        drives.append({"start_ts": start, "end_ts": end, "source": source,
                       "miles": m.get("odometer_driven_mi", m.get("distance_mi")),
                       "alt_ah": m.get("alt_ah"), "peak_bank_v": m.get("peak_bank_v"),
                       "coolant_max_c": m.get("coolant_max_c")})
    out["drives"] = drives
    out["service_log"] = service_log.view(conn, service or [], ctx.tz)
    out["recalls"] = recalls_mod.view(recalls_mod.load(_kv(conn, recalls_mod.KV_KEY)), ctx.vin,
                                      recall_checks)
    return out


# How many closed occurrences the Findings screen lists; the log keeps them all.
CLOSED_SHOWN = 20


def _occurrence(r: dict) -> dict:
    return {k: r[k] for k in ("num", "key", "title", "severity", "opened_ts", "cleared_ts",
                              "explain", "prev_num", "state", "resolution", "notes")}


def numbered(found: list, log: list[dict]) -> list[dict]:
    """Findings as dicts with their occurrence number and state (open, fix
    noted, cleared and waiting for a note, closed), each carrying only its own
    occurrence's notes. Unnumbered while the collector hasn't logged them yet."""
    latest: dict[str, dict] = {}
    for r in log:                                    # newest first
        latest.setdefault(r["key"], r)
    out = []
    for f in found:
        d = f.as_dict()
        r = latest.get(f.key)
        if r is not None:
            ids = {n["id"] for n in r["notes"]}
            d.update(num=r["num"], prev_num=r["prev_num"], state=r["state"],
                     resolution=r["resolution"],
                     notes=[n for n in d["notes"] if n["id"] in ids])
        out.append(d)
    return out


def findings_view(conn: sqlite3.Connection, ctx: Context, now: int | None = None,
                  notes: list[dict] | None = None) -> dict:
    """Findings with the owner's notes on them, numbered (cerberus.findings_log);
    the occurrences the data has cleared that still need a note saying what
    fixed them; the latest closed ones; and notes belonging to none of those,
    newest first, so none is lost."""
    now = int(time.time()) if now is None else now
    notes = notes or []
    found = findings_mod.derive(conn, ctx.findings_settings(), now, notes)
    log = findings_log_mod.history(conn, notes)
    awaiting = [_occurrence(r) for r in log if r["state"] == findings_log_mod.NEEDS_NOTE]
    closed = [_occurrence(r) for r in log if r["state"] == findings_log_mod.CLOSED][:CLOSED_SHOWN]
    shown = {f.key for f in found}
    placed = {n["id"] for r in awaiting + closed for n in r["notes"]}
    return {"now": now, "tz": ctx.tz_name, "temp_unit": ctx.temp_unit,
            "findings": numbered(found, log),
            "awaiting": awaiting, "closed": closed, "numbered": bool(log),
            "other_notes": sorted((n for n in notes
                                   if n["key"] not in shown and n["id"] not in placed),
                                  key=lambda n: -n["ts"])}


def findings_log_view(conn: sqlite3.Connection, ctx: Context,
                      notes: list[dict] | None = None) -> dict:
    """Every numbered occurrence, newest first, with its notes and how it
    ended: the record Co-Pilot learns from."""
    return {"tz": ctx.tz_name, "occurrences": findings_log_mod.history(conn, notes or [])}


def _utc_offset(tz: tzinfo | None, now: int) -> int:
    """The van's UTC offset in seconds now (host local when tz is None)."""
    off = local(now, tz).astimezone().utcoffset() if tz is None else local(now, tz).utcoffset()
    return int(off.total_seconds()) if off else 0


def _since(now: int, rng: str) -> tuple[int, int]:
    back, bucket = RANGES[rng]
    return (0 if back is None else now - back), bucket


def history_view(conn: sqlite3.Connection, ctx: Context, rng: str,
                 now: int | None = None) -> dict:
    if rng not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    now = int(time.time()) if now is None else now
    since, bucket = _since(now, rng)
    # Buckets start on van-local boundaries (a day bucket at local midnight,
    # not UTC's), using today's offset; a DST change shifts one day by an hour.
    off = _utc_offset(ctx.tz, now)
    # Interpolated, not bound: both are ints from this module (RANGES and the
    # zone offset), never from the request.
    t = f"((ts + {int(off)}) / {int(bucket)}) * {int(bucket)} - {int(off)}"
    out: dict = {"range": rng, "bucket_s": bucket, "since": since, "now": now, "tz": ctx.tz_name,
                 "temp_unit": ctx.temp_unit}

    out["bank"] = [list(r) for r in conn.execute(
        f"""
        WITH b AS (
          SELECT ts, AVG(soc) soc, AVG(voltage) v, SUM(current) i
          FROM battery_samples WHERE ts >= ? AND pack_id > 0
          GROUP BY ts HAVING COUNT(*) = ?
        )
        SELECT {t} t, ROUND(AVG(soc), 1), ROUND(AVG(v), 3), ROUND(AVG(i), 2)
        FROM b GROUP BY t ORDER BY t
        """, (since, ctx.pack_count))]
    out["solar_w"] = [list(r) for r in conn.execute(
        f"SELECT {t} t, ROUND(AVG(pv_power), 0) FROM solar_samples "
        "WHERE ts >= ? AND pv_power IS NOT NULL GROUP BY t ORDER BY t", (since,))]
    out["ac_w"] = [list(r) for r in conn.execute(
        f"SELECT {t} t, ROUND(AVG(consumption_w), 0) FROM ac_samples "
        "WHERE ts >= ? AND consumption_w IS NOT NULL GROUP BY t ORDER BY t", (since,))]
    out["dc_w"] = dc_loads_history(conn, ctx, since, t)
    out["cabin_f"] = [list(r) for r in conn.execute(
        f"SELECT {t} t, ROUND(AVG(air_temp_f), 1) FROM cabin_samples "
        "WHERE ts >= ? AND air_temp_f IS NOT NULL GROUP BY t ORDER BY t", (since,))]
    out["outside_f"] = [list(r) for r in conn.execute(
        f"SELECT {t} t, ROUND(AVG(air_temp_f), 1) FROM weather_samples "
        "WHERE ts >= ? AND air_temp_f IS NOT NULL GROUP BY t ORDER BY t", (since,))]
    out["daily_yield_kwh"] = daily_yield(conn, ctx, since)
    return out


def dc_loads_history(conn: sqlite3.Connection, ctx: Context, since: int, t: str) -> list[list]:
    """[bucket, W] of house DC loads, worked out per minute as dc_loads does
    it live: solar + inverter/charger DC current - bank current. Minutes the
    alternator may be charging (ACR connected, engine turning) are left out,
    as are minutes clearly below zero (an unseen charger); the rest clamp at 0."""
    return [list(r) for r in conn.execute(
        f"""
        WITH b0 AS (
          SELECT ts, AVG(voltage) v, SUM(current) i FROM battery_samples
          WHERE ts >= :since AND pack_id > 0 GROUP BY ts HAVING COUNT(*) = :packs
        ),
        b AS (SELECT ts / 60 m, AVG(v) v, AVG(i) i FROM b0 GROUP BY m),
        s AS (SELECT ts / 60 m, AVG(charge_current) a FROM solar_samples
              WHERE ts >= :since GROUP BY m),
        x AS (SELECT ts / 60 m, AVG(COALESCE(inverter_dc_current, 0)) a FROM ac_samples
              WHERE ts >= :since GROUP BY m),
        e AS (SELECT ts / 60 m FROM acr_samples WHERE ts >= :since AND field1 = :acr_on
              UNION SELECT ts / 60 FROM obd_samples
              WHERE ts >= :since AND name = 'rpm' AND value > 0),
        d AS (SELECT b.m * 60 ts, b.v, COALESCE(s.a, 0) + COALESCE(x.a, 0) - b.i a
              FROM b LEFT JOIN s USING (m) LEFT JOIN x USING (m)
              WHERE b.m NOT IN (SELECT m FROM e))
        SELECT {t} t, ROUND(AVG(MAX(a, 0) * v), 0) FROM d
        WHERE a >= -:slack GROUP BY t ORDER BY t
        """, {"since": since, "packs": ctx.pack_count, "acr_on": ACR_CONNECTED,
              "slack": DC_LOADS_SLACK_A})]


def daily_yield(conn: sqlite3.Connection, ctx: Context, since: int) -> list[list]:
    """[van-local date, kWh] per day: the MPPT's own daily counter at its
    highest, which is the day's total (it resets at midnight)."""
    by_day: dict[str, float] = {}
    for t, kwh in conn.execute(
            "SELECT (ts / 3600) * 3600 t, MAX(yield_today_kwh) FROM solar_samples "
            "WHERE ts >= ? AND yield_today_kwh IS NOT NULL GROUP BY t", (since,)):
        day = local(int(t), ctx.tz).date().isoformat()
        by_day[day] = max(by_day.get(day, 0.0), float(kwh))
    return [[d, round(by_day[d], 2)] for d in sorted(by_day)]
