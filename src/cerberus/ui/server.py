"""The UI's HTTP server: stdlib only, read-only database.

API v1 (the contract every client uses: this web app now, a phone app or the
cloud relay later):

  GET  /api/v1/now                live view (api.now_view)
  GET  /api/v1/history?range=..   charts (api.history_view); 24h | 7d | 30d | all
  GET  /api/v1/findings           findings, numbered, with owner notes; cleared ones needing
                                  a resolution note; the latest closed ones
  GET  /api/v1/findings/log       every numbered occurrence and how it ended (findings_log)
  GET  /api/v1/health             source freshness, coverage, gaps and causes
                                  and the box's own Wi-Fi network (state, phones joined)
  GET  /api/v1/status             the 24 h status table and the owner's recent notes
                                  (cerberus.status; tools/status_report.py --url)
  GET  /api/v1/about              license, source link (AGPL-3.0 s.13), device id
  GET  /api/v1/context            how this browser reaches the box: box, lan, tailscale or relay (with
                                  the relay's way back and the place's name)
  GET  /api/v1/storage            storage mode: on/off, since, expected end, whether that has
                                  passed, and a suggestion when the van looks stored (cerberus.storage)
  GET  /api/v1/sync               van data sharing: on/off, where to (host only), the tables,
                                  what's waiting per table, and the last pass (never the token)
  GET  /api/v1/health-report      opt-in box health reports: on/off, where to (host only),
                                  and the last attempt with its exact payload (never the token)
  GET  /api/v1/wifi               the box's own Wi-Fi network (cerberus.wifiap): on/off, state, name,
                                  address, phones joined; the password only with a session
  GET  /api/v1/wifi/qr.svg        the QR code a phone's camera reads to join it; needs a session
  POST /api/v1/wifi/identity/new-label-password  the box's local client only: a new password for the box's
                                  label, used from now on (the old label stops working); answers like GET
  GET  /api/v1/wifi/identity      the box's local client only (its cloud agent): the network's name, the
                                  password printed on the box's label, and the UI's address, so KNM's
                                  console can print the label; made if there's none yet
  GET  /api/v1/support/preview    what the support file holds, and its config with secrets removed;
                                  ?position=1 as it would be with position included; needs a session
  GET  /api/v1/support/file       the support file itself (cerberus.supportfile): a zip of status,
                                  health, findings, events, box health, config and logs, no secrets;
                                  position only with ?position=1; needs a session
  GET  /api/v1/settings           editable settings, values and where they came from,
                                  and what setup detection proposes for each
  GET  /api/v1/setup/detect       what the Cerbo reports, and the proposals (cerberus.detect,
                                  plus settings learned from history, cerberus.learn)
  GET  /api/v1/access             the van-network address to open Cerberus at, and whether support
                                  access is on (support: in config); never the tailnet address
  GET  /api/v1/setup/status       set up yet?, the Cerbo connection (never the password)
  POST /api/v1/setup/discover     GX devices on the box's networks       } first-run
  POST /api/v1/setup/probe        {address, password} -> portal ID and   } setup
                                  proposals, read-only                    } (cerberus.
  POST /api/v1/setup/complete     {address, host, password, changes}      }  firstrun);
  POST /api/v1/setup/password     {password}: checked on the Cerbo first  } all need a session
  POST /api/v1/setup/ble/scan     Bluetooth devices nearby, and proposals (cerberus.blescan)
  POST /api/v1/location/phone     {lat, lon, accuracy_m, ts_ms}: this phone's position,
                                  used for the van's only while it is with the van
                                  (cerberus.phonefix); needs a session
  POST /api/v1/settings           {"changes": {key: value}}; needs a session
  POST /api/v1/cloud/link         the box's local client only (cerberus.localclient): store a cloud
                                  service's token and set health_report / sync to its https addresses
  POST /api/v1/cloud/unlink       the local client only: forget the token, health reports and sync off
  POST /api/v1/storage            {"on": true, "until"?: "YYYY-MM-DD", "online"?: bool} or {"on": false};
                                  needs a session, or the box's local client
  POST /api/v1/wifi/password      {}: a new password for the box's Wi-Fi network (the network restarts
                                  with it; joined phones must join again; the box's label stops
                                  working), or {"label": true}: back to the label's; needs a session
  POST /api/v1/inverter/on        {}: turn the inverter back on from charger-only
                                  (cerberus.inverter_idle); needs a session
  POST /api/v1/notes              {key, text, title, num?, kind?}: a note on a finding
                                  (cerberus.notes); kind "resolution" with num says what
                                  fixed that occurrence; needs a session
  POST /api/v1/notes/delete       {id}; needs a session
  POST /api/v1/notes/known        {id, known}: mark a note's finding known, or flag it
                                  again; needs a session
  GET  /api/v1/service            the service log: the owner's service items and the
                                  chassis's events (codes, engine light, service resets)
  POST /api/v1/service            {date, category, text, shop?, odometer_mi?, cost?}: a
                                  service item (cerberus.service_log); needs a session
  POST /api/v1/service/update     {id, ...the same fields}; needs a session
  POST /api/v1/service/delete     {id}; needs a session
  POST /api/v1/recalls/checked    {campaigns: [...], checked: true|false}: the owner looked the
                                  VIN up at NHTSA and marks those recalls checked, or undoes it
                                  (cerberus.recalls); needs a session
  GET  /api/v1/victron/imports    imported VictronConnect settings files per device: what
                                  changed since the previous file, and the check against
                                  what the Cerbo publishes (cerberus.victron_imports)
  POST /api/v1/victron/import     {name, data}: a .vcsf, base64; needs a session
  POST /api/v1/victron/import/delete  {id}; needs a session
  POST /api/v1/auth/login         {"pin": "1234"} -> {"token"}
  POST /api/v1/auth/logout
  POST /api/v1/auth/pin           {"pin"}; sets the first PIN, from the box only

The pre-v1 GET paths (/api/now ...) remain as aliases for open browser tabs.

Static files are served from a fixed allow-list read at startup, never by
joining the request path onto a directory. Every request opens its own
read-only database connection (``mode=ro``): the UI never writes the
database. Its only writes are setup.yaml (cerberus.settings, validated
first) and the PIN file (auth), both beside config.yaml, and during first-run
setup the first config.yaml and the Cerbo password in .env (cerberus.firstrun),
the owner's phone position (cerberus.phonefix), notes on findings
(cerberus.notes), the service log (cerberus.service_log), and imported VictronConnect settings files
(cerberus.victron_imports).
Setup's probe is the only time it talks to the Cerbo: one short read-only
MQTT connection.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import logging
import socket
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from .. import config as cfg_mod
from .. import blescan, detect, firstrun, health, learn, location, notes, phonefix, status
from .. import gxport, healthreport, inverter_idle, localclient, service_log, storage, syncer, victron_imports, wifiap
from .. import recalls, supportfile
from ..secretstore import SecretStore
from .. import settings as settings_mod
from . import access, api, auth

log = logging.getLogger("cerberus.ui")

STATIC = Path(__file__).with_name("static")
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",          # FONTS-LICENSE.txt
}
MAX_BODY = 64 * 1024
KV_DEVICE_ID = "device.id"
LEARN_CACHE_S = 600


LOCAL_SUFFIXES = (".local", ".localhost", ".ts.net", ".home.arpa", ".lan", ".internal")


def host_allowed(addr: str, host_header: str | None) -> bool:
    """Whether a request from `addr` names this box (security review S13: DNS rebinding).

    A page on the internet can rename itself to the box's LAN address; its requests then carry the
    page's own name. On the network, answer only to an IP address, a single-label name (the
    box's hostname, MagicDNS), mDNS or a private suffix, or this machine's own name. Loopback
    (the box itself, tailscale serve, a cloud relay's agent) is decided by phonefix.client_kind."""
    try:
        if ipaddress.ip_address(addr.split("%")[0]).is_loopback:
            return True
    except ValueError:
        return False
    name = phonefix._host_name(host_header)
    if not name:
        return False
    try:
        ipaddress.ip_address(name.strip("[]"))
        return True
    except ValueError:
        pass
    name = name.rstrip(".")
    return "." not in name or name.endswith(LOCAL_SUFFIXES) or name in (socket.gethostname().lower(), socket.getfqdn().lower())


def connect_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{quote(str(Path(db_path).resolve()))}?mode=ro",
                           uri=True, timeout=5)
    conn.execute("PRAGMA query_only = ON")
    return conn


def load_static() -> dict[str, tuple[bytes, str]]:
    files = {}
    for p in STATIC.iterdir():
        if p.is_file() and p.suffix in TYPES:
            files["/" + p.name] = (p.read_bytes(), TYPES[p.suffix])
    files["/"] = files["/index.html"]
    return files


class App:
    """What a request needs: the database, config-derived context, sessions."""

    def __init__(self, db_path: str, pack_count: int, capacity_ah: float | None,
                 tz_name: str | None, path_limit_mohm: float = 75.0,
                 full_remind_days: float = 30.0, source_url: str = "",
                 config_path: str | None = None, charge_on_a: float = 20.0,
                 def_low_pct: float = 20.0, service_due_mi: float = 500.0,
                 temp_unit: str = "F", vin: str | None = None):
        self.db_path = db_path
        self.pack_count = pack_count
        self.capacity_ah = capacity_ah
        self.configured_tz = tz_name
        self.path_limit_mohm = path_limit_mohm
        self.full_remind_days = full_remind_days
        self.source_url = source_url
        self.config_path = config_path
        self.charge_on_a = charge_on_a
        self.def_low_pct = def_low_pct
        self.service_due_mi = service_due_mi
        self.temp_unit = temp_unit
        self.vin = vin
        self.sessions = auth.Sessions(config_path) if config_path else None
        self.wifi_status_dir = wifiap.STATUS_DIR      # written by the cerberus-wifi service
        self.gx_port_status_dir = gxport.STATUS_DIR   # written by the cerberus-gx-port service
        self.static = load_static()

    @classmethod
    def from_config(cls, config_path: str, db_path: str) -> "App":
        ui = cfg_mod.load_ui(config_path)
        return cls(db_path, pack_count=ui.pack_count, capacity_ah=ui.capacity_ah,
                   tz_name=ui.timezone, path_limit_mohm=ui.path_limit_mohm,
                   full_remind_days=ui.full_remind_days, source_url=ui.source_url,
                   config_path=config_path, charge_on_a=ui.charge_on_a,
                   def_low_pct=ui.def_low_pct, service_due_mi=ui.service_due_mi,
                   temp_unit=ui.temperature_unit, vin=ui.vin)

    def reload(self) -> None:
        """Pick up a settings change without restarting (sessions survive)."""
        ui = cfg_mod.load_ui(self.config_path)
        self.pack_count, self.capacity_ah = ui.pack_count, ui.capacity_ah
        self.configured_tz, self.path_limit_mohm = ui.timezone, ui.path_limit_mohm
        self.full_remind_days, self.source_url = ui.full_remind_days, ui.source_url
        self.charge_on_a = ui.charge_on_a
        self.def_low_pct = ui.def_low_pct
        self.service_due_mi = ui.service_due_mi
        self.temp_unit = ui.temperature_unit
        self.vin = ui.vin

    def learned(self, conn: sqlite3.Connection, now: int) -> dict:
        """cerberus.learn's proposals, cached: they read 90 days of history
        and move slowly."""
        hit = getattr(self, "_learned", None)
        if hit and now - hit[0] < LEARN_CACHE_S and hit[1] == self.pack_count:
            return hit[2]
        props = learn.proposals(conn, now, self.pack_count)
        self._learned = (now, self.pack_count, props)
        return props

    def context(self, conn: sqlite3.Connection) -> api.Context:
        # Resolved per request: the GX's zone (kv) can change while travelling.
        row = conn.execute("SELECT value FROM kv WHERE key = ?",
                           (location.KV_TIMEZONE,)).fetchone()
        name = self.configured_tz or (row[0] if row else None)
        return api.Context(pack_count=self.pack_count, capacity_ah=self.capacity_ah,
                           tz=location.zone(name), tz_name=name,
                           path_limit_mohm=self.path_limit_mohm,
                           full_remind_days=self.full_remind_days,
                           def_low_pct=self.def_low_pct,
                           service_due_mi=self.service_due_mi,
                           temp_unit=self.temp_unit, vin=self.vin)


# Sent on every UI response. frame-ancestors 'none' is the modern rule; X-Frame-Options covers
# older browsers. Nothing frames the box UI on purpose: the Cloud relay opens it top-level.
SECURITY_HEADERS = (
    ("X-Frame-Options", "DENY"),
    ("Content-Security-Policy", "frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CerberusUI"

        def log_message(self, fmt, *args):     # access log at debug, not stderr
            log.debug("%s %s", self.address_string(), fmt % args)

        def end_headers(self):
            # On every response, including send_error's: no other site may frame the box UI
            # (clickjacking, security review S18), and no content sniffing.
            for name, value in SECURITY_HEADERS:
                self.send_header(name, value)
            super().end_headers()

        def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _route(self, path: str) -> str | None:
            """The v1 endpoint name, accepting the pre-v1 GET aliases."""
            for prefix in ("/api/v1/", "/api/"):
                if path.startswith(prefix):
                    return path[len(prefix):]
            return None

        # ------------------------------------------------------------ GET
        def do_GET(self):
            if not host_allowed(self.client_address[0], self.headers.get("Host")):
                return self._json(421, {"error": "this box doesn't answer to that name"})
            url = urlsplit(self.path)
            ep = self._route(url.path)
            if ep is not None:
                return self._get_api(ep, url)
            hit = app.static.get(url.path)
            if hit is None:
                return self._json(404, {"error": "not found"})
            return self._send(200, hit[0], hit[1])

        def _detected(self) -> dict:
            """Setup detection; empty if the database can't be read, so the
            settings screen still works without it."""
            try:
                conn = connect_ro(app.db_path)
            except sqlite3.Error:
                return {"inventory": None, "proposals": {}, "notes": []}
            try:
                now = int(time.time())
                view = detect.detect_view(conn, now)
                view["proposals"].update(app.learned(conn, now))
                return view
            except sqlite3.Error:
                log.exception("setup detection failed")
                return {"inventory": None, "proposals": {}, "notes": []}
            finally:
                conn.close()

        def _about(self):
            # Without the database too: a box not set up yet has none.
            device_id = None
            try:
                conn = connect_ro(app.db_path)
                try:
                    row = conn.execute("SELECT value FROM kv WHERE key = ?",
                                       (KV_DEVICE_ID,)).fetchone()
                    device_id = row[0] if row else None
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
            return self._json(200, {
                "license": "AGPL-3.0-or-later", "source_url": app.source_url,
                "device_id": device_id, "api": "v1",
                "pin_set": bool(app.config_path) and auth.has_pin(app.config_path),
                "set_up": self._set_up()})

        def _set_up(self) -> bool:
            return not app.config_path or cfg_mod.is_set_up(app.config_path)

        def _get_api(self, ep, url):
            if ep == "settings":
                return self._settings_view()
            if ep == "setup/status":
                if not app.config_path:
                    return self._json(404, {"error": "setup unavailable"})
                return self._json(200, {"set_up": self._set_up(),
                                        "connection": firstrun.connection(app.config_path),
                                        "pin_set": auth.has_pin(app.config_path)})
            if ep == "setup/detect":
                return self._json(200, self._detected())
            if ep == "context":
                # How this browser is reaching the box, so the UI can say so: in the van (the box
                # itself or its LAN), over Tailscale, or through a cloud relay, with the relay's way back.
                kind = phonefix.client_kind(self.client_address[0], self.headers)
                out = {"via": kind}
                if kind == phonefix.RELAY:
                    back = str(self.headers.get("X-Cerberus-Return") or "")
                    u = urlsplit(back)
                    out["return_url"] = back if u.scheme == "https" and u.hostname and len(back) < 500 else None
                    out["place"] = str(self.headers.get("X-Cerberus-Place") or "")[:80] or None
                return self._json(200, out)
            if ep == "about":
                return self._about()
            if ep == "access":
                return self._json(200, access.view(getattr(app, "port", 8088),
                                                   support_cfg=self._support_cfg()))
            if ep == "victron/imports":
                return self._victron_view()
            if ep in ("support/preview", "support/file"):
                return self._support(ep, url)
            if ep == "wifi/identity":
                # For printing the box's label from KNM's console (Core #53): only the box's own agent,
                # on the box, with its token; never a relayed or remote request.
                if not (app.config_path and localclient.authorized(app.config_path, self.client_address[0], self.headers)):
                    return self._json(403, {"error": "only the box's local client"})
                store = SecretStore.for_config(app.config_path)
                name, _ = wifiap.identity(store)
                s = wifiap.settings_from(cfg_mod.read_raw(app.config_path))
                log.info("box Wi-Fi identity given to the local client (for the box's label)")
                return self._json(200, {"ssid": name, "password": store.get(wifiap.LABEL_SECRET),
                                        "url": f"http://{ipaddress.ip_interface(s.address).ip}:{wifiap.UI_PORT}",
                                        "enabled": s.enabled})
            try:
                conn = connect_ro(app.db_path)
            except sqlite3.Error as err:
                return self._json(503, {"error": f"database unavailable: {err}"})
            try:
                ctx = app.context(conn)
                if ep == "now":
                    return self._json(200, api.now_view(conn, ctx, notes=self._notes()))
                if ep == "chassis":
                    return self._json(200, api.chassis_view(
                        conn, ctx, notes=self._notes(), service=self._service(),
                        recall_checks=recalls.read_checks(app.config_path, app.vin)))
                if ep == "service":
                    return self._json(200, service_log.view(conn, self._service(), ctx.tz))
                if ep == "status":
                    view = status.status_view(conn, int(time.time()), ctx.tz, notes=self._notes())
                    return self._json(200, {**view, "tz": ctx.tz_name})
                if ep == "health":
                    now = int(time.time())
                    st = wifiap.read_status(app.wifi_status_dir)
                    wifi = {**wifiap.health(st, now), "error": st.get("error") if isinstance(st.get("error"), str) else None}
                    return self._json(200, {**health.health_view(conn, now, ctx.tz),
                                            "remote": access.remote(self._support_cfg()), "wifi": wifi,
                                            "gx_port": self._gx_port_view(conn, now)})
                if ep == "health-report":
                    return self._json(200, self._health_report_view(conn))
                if ep == "sync":
                    return self._json(200, self._sync_view(conn))
                if ep == "wifi":
                    return self._json(200, self._wifi_view())
                if ep == "wifi/qr.svg":
                    if not (app.config_path and app.sessions.valid(self._token())):
                        return self._json(401, {"error": "enter the PIN to see the Wi-Fi QR code"})
                    view = self._wifi_view()
                    if not (view.get("ssid") and view.get("password")):
                        return self._json(404, {"error": "the box's Wi-Fi network isn't running"})
                    svg = wifiap.qr_svg(wifiap.join_uri(view["ssid"], view["password"]))
                    return self._send(200, svg.encode(), "image/svg+xml")
                if ep == "storage":
                    if not app.config_path:
                        return self._json(404, {"error": "storage mode unavailable"})
                    now = int(time.time())
                    return self._json(200, storage.view(conn, app.config_path, now,
                                                        location.local(now, ctx.tz).date()))
                if ep == "findings":
                    return self._json(200, api.findings_view(conn, ctx, notes=self._notes()))
                if ep == "findings/log":
                    return self._json(200, api.findings_log_view(conn, ctx, notes=self._notes()))
                if ep == "history":
                    rng = parse_qs(url.query).get("range", ["24h"])[0]
                    try:
                        return self._json(200, api.history_view(conn, ctx, rng))
                    except ValueError as err:
                        return self._json(400, {"error": str(err)})
                return self._json(404, {"error": "not found"})
            except sqlite3.Error as err:
                log.exception("api query failed")
                return self._json(503, {"error": f"database error: {err}"})
            finally:
                conn.close()

        def _support(self, ep, url):
            """The support file (Core #44): signed in only, as it holds the van's config and logs."""
            if not app.config_path:
                return self._json(404, {"error": "support file unavailable"})
            if not app.sessions.valid(self._token()):
                return self._json(401, {"error": "enter the PIN to make a support file"})
            with_pos = parse_qs(url.query).get("position", ["0"])[0] in ("1", "true", "yes")
            if ep == "support/preview":
                return self._json(200, supportfile.preview(app.config_path, with_pos))
            now = int(time.time())
            ctx = None
            try:
                conn = connect_ro(app.db_path)
                try:
                    ctx = app.context(conn)
                finally:
                    conn.close()
            except sqlite3.Error:
                pass                       # the file says the database couldn't be read
            files = supportfile.build(app.config_path, app.db_path, include_position=with_pos, now=now, ctx=ctx)
            device = json.loads(files["box.json"]).get("device_id")
            body = supportfile.zip_bytes(files, now)
            name = supportfile.filename(device, now)
            log.info("support file made for %s (%d files, %d bytes, position %s)", self.client_address[0],
                     len(files), len(body), "included" if with_pos else "left out")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _health_report_view(self, conn):
            """What the owner needs to see about health reports: whether they're on,
            where they go, and the last one exactly as sent."""
            row = conn.execute("SELECT value FROM kv WHERE key = ?",
                               (healthreport.KV_LAST,)).fetchone()
            try:
                last = json.loads(row[0]) if row else None
            except ValueError:
                last = None
            enabled, host, interval = False, None, None
            if app.config_path:
                try:
                    hr = cfg_mod.load(app.config_path).health_report
                    enabled, interval = hr.enabled, hr.interval_seconds
                    host = urlsplit(hr.target_url).netloc or None
                except Exception:          # a config that doesn't load: show what was sent
                    pass
            return {"enabled": enabled, "target_host": host, "interval_s": interval, "last": last}

        def _support_cfg(self):
            if not app.config_path:
                return None
            try:
                return cfg_mod.load(app.config_path).support
            except Exception:              # not set up, or a config that doesn't load
                return None

        def _gx_port_view(self, conn, now):
            """The GX's own cable (cerberus.gxport) for the Health page, and which way the collector
            reaches the GX right now (its live view's ``via``). Local only, never in the health report."""
            out = gxport.health(gxport.read_status(app.gx_port_status_dir), now)
            try:
                row = conn.execute("SELECT value FROM kv WHERE key = 'live.snapshot'").fetchone()
                gx = (json.loads(row[0]) or {}).get("gx") if row else None
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                gx = None
            gx = gx if isinstance(gx, dict) else {}
            out["via"] = gx.get("via") if gx.get("lan") == "ok" else (
                "cloud" if gx.get("fallback") == "delivering" else None)
            return out

        def _wifi_view(self):
            """The box's own network: what the setting says, what the service reports, and how to join.
            The password only for someone with the PIN."""
            enabled = True
            if app.config_path:
                try:
                    enabled = wifiap.settings_from(cfg_mod.read_raw(app.config_path)).enabled
                except (wifiap.WifiError, cfg_mod.ConfigError, OSError):
                    pass
            st = wifiap.read_status(app.wifi_status_dir)
            out = {"enabled": enabled, "state": st.get("state", "unknown"), "error": st.get("error"),
                   "ssid": st.get("ssid"), "address": st.get("address"), "security": st.get("security"),
                   "channel": st.get("channel"), "clients": st.get("clients"), "since": st.get("since")}
            if st.get("address"):
                out["url"] = f"http://{st['address']}:{wifiap.UI_PORT}"
            if app.config_path:
                store = SecretStore.for_config(app.config_path)
                out["on_label"] = wifiap.on_label(store)      # whether the box's label still works
                if app.sessions.valid(self._token()):
                    out["password"] = store.get(wifiap.SECRET)
            return out

        def _sync_view(self, conn):
            """Van data sharing as the owner sees it: on or off, where to, what's waiting."""
            sc = None
            if app.config_path:
                try:
                    sc = cfg_mod.load(app.config_path).sync
                except Exception:          # a config that doesn't load: say so, show nothing waiting
                    pass
            if sc is None:
                return {"enabled": False, "target_host": None, "tables": [], "waiting": [], "last": None}
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (syncer.KV_LAST,)).fetchone()
            try:
                last = json.loads(row[0]) if row else None
            except ValueError:
                last = None
            return {"enabled": sc.enabled, "target_host": urlsplit(sc.target_url).netloc or None,
                    "tables": list(sc.tables), "share_position": sc.share_position, "metered": sc.metered,
                    "waiting": syncer.backlog(conn, sc), "last": last}

        def _victron_view(self):
            if not app.config_path:
                return self._json(404, {"error": "settings unavailable"})
            # The check against the Cerbo needs the database; the report
            # works without it.
            try:
                conn = connect_ro(app.db_path)
            except sqlite3.Error:
                conn = None
            try:
                return self._json(200, victron_imports.view(app.config_path, conn))
            finally:
                if conn is not None:
                    conn.close()

        def _notes(self) -> list[dict]:
            return notes.read(app.config_path) if app.config_path else []

        def _service(self) -> list[dict]:
            return service_log.read(app.config_path) if app.config_path else []

        def _settings_view(self):
            if not app.config_path:
                return self._json(404, {"error": "settings unavailable"})
            if not self._set_up():
                return self._json(200, {"settings": [], "set_up": False,
                                        "signed_in": app.sessions.valid(self._token())})
            det = self._detected()
            inv = det["inventory"]
            try:
                return self._json(200, {
                    "settings": settings_mod.current(app.config_path, det["proposals"]),
                    "signed_in": app.sessions.valid(self._token()),
                    "detect": {"ts": inv["ts"] if inv else None, "notes": det["notes"]}})
            except cfg_mod.ConfigError as err:
                return self._json(500, {"error": f"configuration does not load: {err}"})

        # ------------------------------------------------------------ POST
        def _pin_bucket(self, addr: str) -> str:
            """Who a PIN attempt counts against. Relayed and `tailscale serve` requests all come from
            loopback, so they count against the person (relay) or the forwarded address instead;
            otherwise one remote guesser would lock out every remote user."""
            kind = phonefix.client_kind(addr, self.headers)
            if kind == phonefix.RELAY:
                return "relay:" + str(self.headers.get("X-Cerberus-Relay-User") or "?")[:64]
            fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            return f"fwd:{fwd[:64]}" if kind == phonefix.TAILSCALE and fwd else addr

        def _token(self) -> str | None:
            h = self.headers.get("Authorization", "")
            return h[7:].strip() if h.startswith("Bearer ") else None

        def _body(self) -> dict | None:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if n <= 0 or n > MAX_BODY:
                return None
            try:
                data = json.loads(self.rfile.read(n))
            except ValueError:
                return None
            return data if isinstance(data, dict) else None

        def do_POST(self):
            if not host_allowed(self.client_address[0], self.headers.get("Host")):
                return self._json(421, {"error": "this box doesn't answer to that name"})
            url = urlsplit(self.path)
            if not url.path.startswith("/api/v1/") or not app.config_path:
                return self._json(404, {"error": "not found"})
            ep = url.path[len("/api/v1/"):]
            body = self._body()
            if body is None:
                return self._json(400, {"error": "expected a JSON object body"})
            addr = self.client_address[0]
            local = localclient.authorized(app.config_path, addr, self.headers)
            try:
                if ep == "wifi/identity/new-label-password":
                    # KNM's console replacing a lost label (Core #53): only the box's own agent.
                    if not local:
                        return self._json(403, {"error": "only the box's local client"})
                    store = SecretStore.for_config(app.config_path)
                    name, _ = wifiap.identity(store)
                    pw = wifiap.new_label_password(store)
                    s = wifiap.settings_from(cfg_mod.read_raw(app.config_path))
                    log.info("box Wi-Fi: a new label password, from the local client")
                    return self._json(200, {"ssid": name, "password": pw, "enabled": s.enabled,
                                            "url": f"http://{ipaddress.ip_interface(s.address).ip}:{wifiap.UI_PORT}"})
                if ep in ("cloud/link", "cloud/unlink"):
                    # Only the box's own local client (cerberus.localclient), never a person or the network.
                    if not local:
                        return self._json(403, {"error": "only the box's local client can link it to a cloud service"})
                    try:
                        done = (localclient.link(app.config_path, body) if ep == "cloud/link"
                                else localclient.unlink(app.config_path))
                    except localclient.LocalClientError as err:
                        return self._json(400, {"error": str(err)})
                    app.reload()
                    return self._json(200, done)
                if ep == "auth/login":
                    return self._json(200, {"token": app.sessions.login(body.get("pin"), addr, self._pin_bucket(addr))})
                if ep == "auth/logout":
                    app.sessions.logout(self._token())
                    return self._json(200, {"ok": True})
                if ep == "auth/pin":
                    # The first PIN only, and only from the box itself; changing
                    # it later is `python -m cerberus.ui --set-pin` on the box.
                    # Not the peer address alone: `tailscale serve` connects
                    # from localhost too (cerberus.phonefix.client_kind).
                    if phonefix.client_kind(addr, self.headers) != phonefix.BOX:
                        return self._json(403, {"error": "set the PIN on the box itself"})
                    if auth.has_pin(app.config_path):
                        return self._json(409, {"error": "a PIN is already set"})
                    auth.set_pin(app.config_path, body.get("pin"))
                    return self._json(200, {"token": app.sessions.login(body.get("pin"), addr)})
                if ep == "settings":
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "enter the PIN to change settings"})
                    changes = body.get("changes")
                    if not isinstance(changes, dict) or not changes:
                        return self._json(400, {"error": "expected {\"changes\": {...}}"})
                    changes, notice = settings_mod.expand_zip(changes)
                    settings_mod.apply(app.config_path, changes)
                    updated = settings_mod.current(app.config_path,
                                                   self._detected()["proposals"])
                    app.reload()
                    log.info("settings changed from %s: %s", addr, sorted(changes))
                    return self._json(200, {"settings": updated, "restarting": True,
                                            "notice": notice})
                if ep in ("notes", "notes/delete", "notes/known"):
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "sign in (Settings) to add or delete notes"})
                    return self._notes_post(ep, body, addr)
                if ep in ("service", "service/update", "service/delete"):
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "sign in (Settings) to change the service log"})
                    return self._service_post(ep, body, addr)
                if ep == "recalls/checked":
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "sign in (Settings) to mark recalls"})
                    if not app.vin:
                        return self._json(409, {"error": "set the VIN in Settings first"})
                    try:
                        marks = recalls.set_checked(app.config_path, app.vin, body.get("campaigns"),
                                                    body.get("checked") is not False)
                    except ValueError as err:
                        return self._json(400, {"error": str(err)})
                    log.info("recalls %s marked %s from %s", body.get("campaigns"),
                             "checked" if body.get("checked") is not False else "unchecked", addr)
                    return self._json(200, {"checked": marks})
                if ep in ("victron/import", "victron/import/delete"):
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "sign in (Settings) to import settings files"})
                    return self._victron_post(ep, body, addr)
                if ep == "storage":
                    if not (local or app.sessions.valid(self._token())):
                        return self._json(401, {"error": "enter the PIN to change storage mode"})
                    now = int(time.time())
                    try:
                        if body.get("on") is True:
                            st = storage.start(app.config_path, now, until=body.get("until"),
                                               online=body.get("online") is True,
                                               by="cloud" if local else "owner")
                        elif body.get("on") is False:
                            st = storage.end(app.config_path, now, by="cloud" if local else "owner",
                                             reason="cloud" if local else "owner")
                        else:
                            return self._json(400, {"error": 'expected {"on": true|false}'})
                    except storage.StorageError as err:
                        return self._json(400, {"error": str(err)})
                    log.info("storage mode %s from %s", "on" if st.on else "off", "the local client" if local else addr)
                    return self._json(200, {"storage": storage.view(None, app.config_path, now,
                                                                    location.local(now, None).date())})
                if ep == "wifi/password":
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "enter the PIN to change the Wi-Fi password"})
                    if not app.config_path:
                        return self._json(404, {"error": "no settings folder"})
                    store = SecretStore.for_config(app.config_path)
                    if body.get("label") is True:
                        try:
                            wifiap.use_label_password(store)
                        except wifiap.WifiError as err:
                            return self._json(400, {"error": str(err)})
                        log.info("box Wi-Fi back to the label's password, from %s", addr)
                    else:
                        if not store.get(wifiap.LABEL_SECRET) and store.get(wifiap.SECRET):
                            store.set(wifiap.LABEL_SECRET, store.get(wifiap.SECRET))   # keep what the label has
                        store.set(wifiap.SECRET, wifiap.new_password())
                        log.info("box Wi-Fi password changed from %s", addr)
                    return self._json(200, {"ok": True, "on_label": wifiap.on_label(store)})
                if ep == "inverter/on":
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "enter the PIN to turn the inverter on"})
                    inverter_idle.write_request(app.config_path, int(time.time()), addr)
                    log.info("turn inverter on requested from %s", addr)
                    return self._json(200, {"ok": True})
                if ep == "location/phone":
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "enter the PIN to share this phone's location"})
                    return self._phone_fix(body, addr)
                if ep.startswith("setup/"):
                    if not app.sessions.valid(self._token()):
                        return self._json(401, {"error": "enter the PIN to set up Cerberus"})
                    return self._setup_post(ep[len("setup/"):], body, addr)
            except auth.AuthError as err:
                return self._json(403, {"error": str(err)})
            except firstrun.SetupError as err:
                return self._json(400, {"error": str(err), "code": err.code})
            except cfg_mod.ConfigError as err:
                return self._json(400, {"error": str(err)})
            except notes.NoteError as err:
                return self._json(400, {"error": str(err)})
            except service_log.ServiceError as err:
                return self._json(400, {"error": str(err)})
            except victron_imports.VictronImportError as err:
                return self._json(400, {"error": str(err)})
            return self._json(404, {"error": "not found"})

        def _notes_post(self, ep: str, body: dict, addr: str):
            if ep == "notes":
                note = notes.add(app.config_path, body.get("key"), body.get("text"),
                                 body.get("title"), known=body.get("known") is True,
                                 num=body.get("num"), kind=body.get("kind") or "note")
                log.info("%s added on %s #%s from %s%s", note["kind"], note["key"], note["num"],
                         addr, " (marked known)" if note["known"] else "")
                return self._json(200, {"note": note})
            if ep == "notes/known":
                if not notes.set_known(app.config_path, body.get("id"), body.get("known") is True):
                    return self._json(404, {"error": "no such note"})
                log.info("note %s known=%s from %s", body.get("id"), body.get("known") is True, addr)
                return self._json(200, {"ok": True})
            if not notes.delete(app.config_path, body.get("id")):
                return self._json(404, {"error": "no such note"})
            log.info("note %s deleted from %s", body.get("id"), addr)
            return self._json(200, {"ok": True})

        def _service_post(self, ep: str, body: dict, addr: str):
            if ep == "service":
                entry = service_log.add(app.config_path, body)
                log.info("service item %s (%s, %s) added from %s",
                         entry["id"], entry["category"], entry["date"], addr)
                return self._json(200, {"entry": entry})
            if ep == "service/update":
                entry = service_log.update(app.config_path, body.get("id"), body)
                if entry is None:
                    return self._json(404, {"error": "no such entry"})
                log.info("service item %s updated from %s", entry["id"], addr)
                return self._json(200, {"entry": entry})
            if not service_log.delete(app.config_path, body.get("id")):
                return self._json(404, {"error": "no such entry"})
            log.info("service item %s deleted from %s", body.get("id"), addr)
            return self._json(200, {"ok": True})

        def _victron_post(self, ep: str, body: dict, addr: str):
            if ep == "victron/import/delete":
                if not victron_imports.delete(app.config_path, body.get("id")):
                    return self._json(404, {"error": "no such import"})
                log.info("victron import %s deleted from %s", body.get("id"), addr)
                return self._json(200, {"ok": True})
            try:
                raw = base64.b64decode(str(body.get("data") or ""), validate=True)
            except (binascii.Error, ValueError):
                return self._json(400, {"error": "the file didn't upload correctly; try again"})
            entry = victron_imports.add(app.config_path, body.get("name"), raw)
            log.info("victron import %s (%s, device %s) from %s",
                     entry["id"], entry["name"], entry["device"], addr)
            return self._json(200, {"import": entry})

        def _phone_fix(self, body: dict, addr: str):
            now = int(time.time())
            try:
                fix = phonefix.parse_fix(body, now)
            except ValueError as err:
                return self._json(400, {"error": str(err)})
            kind = phonefix.client_kind(addr, self.headers)
            peer = path = None
            if kind == phonefix.TAILSCALE:
                peer = phonefix.tailnet_peer(addr, self.headers)
                path = access.peer_on_lan(peer) if peer else None
                if path:
                    kind = phonefix.TAILSCALE_LOCAL
            why = None
            if storage.read(app.config_path).on:
                # Stored: a phone's position never moves the van unless the van is moving.
                try:
                    conn = connect_ro(app.db_path)
                    try:
                        why = phonefix.moving(conn, now, app.charge_on_a)
                    finally:
                        conn.close()
                except sqlite3.Error:
                    why = None
                if not why:
                    return self._json(200, {"accepted": False, "via": kind, "reason": (
                        "The van is in storage, so this phone's position isn't used unless the van is moving.")})
            if kind in (phonefix.TAILSCALE, phonefix.RELAY):
                try:
                    conn = connect_ro(app.db_path)
                    try:
                        why = phonefix.moving(conn, now, app.charge_on_a)
                    finally:
                        conn.close()
                except sqlite3.Error:
                    why = None
            ok, reason = phonefix.judge(kind, fix, now, why)
            if ok:
                phonefix.write(app.config_path, fix, kind)
            log.info("phone position from %s (%s%s%s): %s", addr, kind,
                     f", tailnet {peer}" if peer else "", f" direct at {path}" if path else "",
                     "used" if ok else "not used")
            return self._json(200, {"accepted": ok, "reason": reason, "via": kind})

        def _setup_post(self, what: str, body: dict, addr: str):
            password = str(body.get("password") or "")
            if what == "ble/scan":
                log.info("setup: Bluetooth scan for %s", addr)
                try:
                    found = blescan.scan()
                except Exception as err:          # no adapter, no permission, bleak missing
                    return self._json(503, {"error": f"Bluetooth scan failed: {err}"})
                return self._json(200, {"found": found, "proposals": blescan.proposals(found)})
            if what == "discover":
                return self._json(200, {"candidates": firstrun.discover()})
            if what == "probe":
                address = str(body.get("address") or "").strip()
                if not address or not password:
                    return self._json(400, {"error": "enter the Cerbo's address and password"})
                log.info("setup: probing %s for %s", address, addr)
                return self._json(200, firstrun.probe(address, password))
            if what == "complete":
                address = str(body.get("address") or "").strip()
                host = str(body.get("host") or address).strip()
                changes = body.get("changes") or {}
                if not address or not password or not isinstance(changes, dict):
                    return self._json(400, {"error": "address, password and changes are needed"})
                # Probed again here, not taken from the client: the portal ID
                # and password that get written are ones the Cerbo accepted.
                changes, _ = settings_mod.expand_zip(changes)
                portal = firstrun.probe(address, password)["portal_id"]
                firstrun.complete(app.config_path, address, host, password, portal,
                                  changes, str(Path(app.db_path).resolve()))
                app.reload()
                log.info("setup: completed from %s (Cerbo %s at %s)", addr, portal, host)
                return self._json(200, {"ok": True, "portal_id": portal})
            if what == "password":
                conn = firstrun.connection(app.config_path)
                if conn is None:
                    return self._json(409, {"error": "set up the Cerbo connection first"})
                if not password:
                    return self._json(400, {"error": "enter the new password"})
                last = None
                for host in conn["hosts"]:
                    try:
                        firstrun.probe(host, password)
                        break
                    except firstrun.SetupError as err:
                        last = err
                        if "Wrong password" in str(err):
                            raise
                else:
                    raise last or firstrun.SetupError("no Cerbo address configured")
                firstrun.change_password(app.config_path, password)
                log.info("setup: Cerbo password changed from %s", addr)
                return self._json(200, {"ok": True, "restarting": True})
            return self._json(404, {"error": "not found"})

    return Handler


def serve(app: App, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    app.port = httpd.server_address[1]
    httpd.daemon_threads = True
    return httpd
