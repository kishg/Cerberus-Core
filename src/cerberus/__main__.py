from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import uuid

import yaml
import time
from dataclasses import replace
from pathlib import Path

from . import config as cfg_mod
from . import detect as detect_mod
from . import detectors as detectors_mod
from . import envfile
from . import gxlink, gxport
from . import phonefix
from . import storage as storage_mod
from . import drives as drives_mod
from . import heater as heater_mod
from . import inverter_idle as inverter_idle_mod
from . import live as live_mod
from .ha_mqtt import HaBroker, NoBroker
from . import vehicle as vehicle_mod
from . import fastcapture as fastcapture_mod
from . import findings as findings_mod
from . import findings_log as findings_log_mod
from . import vrm_cloud
from . import solar_path as solar_path_mod
from .ac import AcState
from .alarms import AlarmState, parse_alarm_topic
from .db import Db
from .device_settings import SettingsRecorder
from .events import Severity, make as make_event
from .location import VanLocation
from .log import setup_logging
from .model import SOURCE_MONITOR, BankState, parse_batteries_array, parse_battery_monitor
from .mqtt_client import CerboMqtt
from .publisher import Publisher
from .solar import SolarState
from .syncer import Syncer
from . import healthreport as healthreport_mod
from .govee_cloud import fetch as fetch_govee_cloud
from .weather import fetch as fetch_weather
from . import recalls as recalls_mod

log = logging.getLogger("cerberus")

HEARTBEAT_STALE_SECONDS = 60
LIVENESS_CHECK_PERIOD = 5
BLE_TICK_PERIOD = 15           # publish BLE-derived stats this often
BLE_FRESHNESS_SECONDS = 120    # ignore BLE samples older than this
OBD_TICK_PERIOD = 5            # engine RPM moves fast; republish it often
# Tighter than BLE_FRESHNESS_SECONDS on purpose. The sidecar polls every 2 s
# while the engine runs and stops writing entirely the moment the ignition goes
# off, so anything older than this means "not running" — and a stale RPM is the
# one reading here that must never linger.
OBD_FRESHNESS_SECONDS = 30
CABIN_TICK_PERIOD = 60         # BLE samples once a minute; nothing to gain faster
# Twice the cloud poll interval (5 min) plus slack, so one failed cloud fetch
# while out of BLE range does not flap the HA entity unavailable.
CABIN_FRESHNESS_SECONDS = 900
AC_PUBLISH_PERIOD = 5          # AC topics arrive at wire rate; publish this often
SOLAR_PUBLISH_PERIOD = 5       # same for the solarcharger tree
ARRAY_VOC_MARGIN = 1.25        # PV above array_voc_v by this much = misconfigured
UPTIME_PERIOD = 300            # collector_uptime cadence; health reads it
KV_DEVICE_ID = "device.id"     # stable box identity (pairing, sync, relay later)
KV_STORAGE = "storage.state"    # on/off as last turned into an event (cerberus.storage)
# A drive is only processed SETTLE_S (15 min) after it ends, so checking more
# often than this buys nothing; each check is a few indexed queries.
DRIVES_TICK_PERIOD = 300
FINDINGS_TICK_PERIOD = 300     # numbering findings (cerberus.findings_log)
CLOUD_RETRY_SECONDS = 300       # after a failed cloud start (no internet, VRM down)
KV_IDLE_REQUEST = "inverter_idle.request_handled"  # ts of the last button press acted on
HEATER_TICK_PERIOD = 30         # one ac_samples write; on/off within a sample


def should_force_reconnect(
    cerbo_online: bool,
    ever_saw_heartbeat: bool,
    mqtt_connected: bool,
) -> bool:
    """Whether a stalled data feed warrants rebuilding the MQTT session.

    The target is the half-open connection: paho still reports connected, so
    nothing in mqtt_client can notice, but the GX stopped publishing because
    its keepalive expired. Only the data feed reveals it.

    Requires ever_saw_heartbeat so startup doesn't immediately force a
    reconnect — before the first heartbeat arrives the Cerbo reads as offline
    purely because we haven't heard from it yet, which is not a stall.
    """
    return (not cerbo_online) and ever_saw_heartbeat and mqtt_connected


class Cerberus:
    def __init__(self, cfg: cfg_mod.Config) -> None:
        self.cfg = cfg
        self.db = Db(cfg.storage.sqlite_path)
        self.detectors = detectors_mod.from_config(
            cfg.thresholds, cfg.full_charge, self.db.kv_mapping()
        )
        self.cold_charge = detectors_mod.ColdChargeDetector(
            low_c=float(cfg.thresholds.get("cold_charge_c", cfg.thresholds.get("temp_low_c", 5))),
            min_charge_a=float(cfg.thresholds.get("cold_charge_min_a", 5)),
            sustain_seconds=int(cfg.thresholds.get("cold_charge_sustain_seconds", 60)),
        )
        self.cell_detector = detectors_mod.CellImbalanceDetector(
            in_pack_threshold_mv=float(cfg.thresholds.get("cell_imbalance_in_pack_mv", 50)),
            cross_pack_threshold_mv=float(cfg.thresholds.get("cell_imbalance_cross_pack_mv", 100)),
            sustain_seconds=int(cfg.thresholds.get("cell_imbalance_sustain_seconds", 60)),
        )
        self.solar_open_detector = detectors_mod.SolarOutputOpenDetector(
            pv_voltage_min=float(cfg.thresholds.get("solar_open_pv_voltage_min", 15.0)),
            sustain_seconds=int(cfg.thresholds.get("solar_open_sustain_seconds", 90)),
            full_soc_guard_pct=float(cfg.thresholds.get("solar_open_full_soc_pct", 97)),
            charging_guard_a=float(cfg.thresholds.get("solar_open_charging_guard_a", 20.0)),
            open_circuit_voltage=float(cfg.thresholds.get("solar_open_circuit_voltage", 18.5)),
            recent_power_w=float(cfg.thresholds.get("solar_open_recent_power_w", 25.0)),
            recent_window_seconds=int(cfg.thresholds.get("solar_open_recent_window_seconds", 600)),
            voc_vmp_ratio=float(cfg.thresholds.get("solar_open_voc_vmp_ratio", 1.15)),
            float_state=int(cfg.thresholds.get("solar_open_float_state", 5)),
        )
        self.alarms = AlarmState()
        self.fast = fastcapture_mod.FastCapture(self.db, cfg.fast_capture)
        self.last_fast_load_ts: float = 0.0
        self.ac = AcState()
        self.solar = SolarState()
        self.bank: BankState | None = None
        self.last_heartbeat_ts: int = 0
        self.last_sample_ts: int = 0
        # When each on-change topic last actually arrived, as opposed to when
        # it was last written. _carry_forward_tick uses the gap between the two.
        self.last_batteries_msg_ts: int = 0
        self.last_temp_msg_ts: dict[int, int] = {}
        self.last_wifi_msg_ts: int = 0
        self.last_ac_sample_ts: int = 0
        self.last_ac_publish_ts: int = 0
        self.last_solar_sample_ts: int = 0
        self.last_solar_publish_ts: int = 0
        self.last_ble_tick_ts: int = 0
        self.last_obd_tick_ts: int = 0
        # True until a tick finds no fresh engine row, so the first tick after a
        # restart clears whatever the last run left retained on the broker.
        self._engine_live: bool = True
        self.last_cabin_tick_ts: int = 0
        self.last_weather_tick_ts: int = 0
        self.last_govee_cloud_tick_ts: int = 0
        self.govee_api_key: str = os.environ.get("GOVEE_API_KEY", "").strip()
        if self.cfg.govee_cloud.enabled and not self.govee_api_key:
            log.warning("govee_cloud.enabled but GOVEE_API_KEY is not set — "
                        "cabin cloud fallback disabled")
        self.last_drives_tick_ts: int = 0
        self.last_heater_tick_ts: int = 0
        # Idle shut-off (cerberus.inverter_idle): its state survives restarts,
        # so "we switched it off" is still known after a settings change.
        self.idle_state = inverter_idle_mod.State.from_json(
            self.db.get_kv(inverter_idle_mod.KV_STATE))
        self.idle_request_handled: int = int(self.db.get_kv(KV_IDLE_REQUEST) or 0)
        # instance -> {"soh": float, "capacity_ah": float}. Keyed by Victron
        # device instance because that is what the topic carries; the pack_id
        # mapping comes from the Batteries array, which is the only place the
        # uc token appears.
        self.pack_health: dict[int, dict[str, float]] = {}
        # instance -> {"temperature_c": float, "raw_value": float}. The two
        # arrive on separate topics and at different times, so they are paired
        # here rather than written as they land.
        self.temps: dict[int, dict[str, float]] = {}
        # Throttle per instance, not globally. Probes update independently, and
        # a shared stamp lets whichever one publishes first suppress the others
        # for a whole interval — which would silently drop a second sensor.
        self.last_temp_sample_ts: dict[int, int] = {}
        self.wifi: dict[str, object] = {}
        self.location = VanLocation(self.db.kv_mapping())
        self.last_wifi_sample_ts: int = 0
        self._was_online: bool | None = None
        self.stop_evt = threading.Event()

        # A monitor-measured bank is one entry, pack_id 1.
        pack_ids = ((1,) if cfg.bank.source == SOURCE_MONITOR
                    else tuple(sorted(set(cfg.packs.values()))))
        # Every name either source writes under; usually just "cabin".
        cabin_names = set(cfg.ble.cabin_sensors.values()) if cfg.ble.enabled else set()
        if cfg.govee_cloud.enabled:
            cabin_names.add(cfg.govee_cloud.sensor)
        self.cabin_sensors = tuple(sorted(cabin_names))
        self.settings = (SettingsRecorder(self.db, cfg.victron.expect)
                         if cfg.victron.record_settings else None)
        self.mqtt = CerboMqtt(
            cfg.mqtt,
            on_batteries=self._on_batteries,
            on_heartbeat=self._on_lan_heartbeat,
            on_alarm=self._on_alarm,
            on_ac=self._on_ac,
            on_solar=self._on_solar,
            on_battery_health=self._on_battery_health,
            on_temperature=self._on_temperature,
            on_wifi=self._on_wifi,
            on_location=self._on_location,
            on_dc=self._on_dc,
            on_setting=self.settings.on_message if self.settings else None,
            # Cerberus's own topics go to HA's broker below, not the Cerbo.
            own_topics=False,
        )
        self.ha = HaBroker(
            cfg.ha_mqtt.host, cfg.ha_mqtt.port,
            availability_topic=f"{cfg.mqtt.publish_namespace}/availability",
            on_ready=self._on_ha_ready,
            subscriptions=cfg.ha_mqtt.import_topics,
            on_message=self._on_ha_import,
        ) if cfg.ha_mqtt.enabled else NoBroker()
        self.publisher = Publisher(
            mqtt=self.ha,
            namespace=cfg.mqtt.publish_namespace,
            discovery_prefix=cfg.mqtt.ha_discovery_prefix,
            pack_ids=pack_ids,
            monitor=cfg.bank.source == SOURCE_MONITOR,
            ble_enabled=cfg.ble.enabled,
            obd_enabled=cfg.obd.enabled,
            cabin_sensors=self.cabin_sensors,
        )
        self.syncer = Syncer(cfg.sync, self.db)
        # VRM cloud fallback (cerberus.vrm_cloud): a second, read-only client
        # that only exists while the local link is down.
        self.vrm_token: str = os.environ.get("VRM_TOKEN", "").strip()
        if cfg.mqtt.cloud_fallback and not self.vrm_token:
            log.warning("mqtt.cloud_fallback set but VRM_TOKEN is not — "
                        "cloud fallback disabled")
        self.cloud: CerboMqtt | None = None
        self._local_down_since: float | None = None
        self._cloud_next_try: float = 0.0
        # What's true about the GX link, for the status line, HA and the health report (#66).
        self.gx = gxlink.LinkWatch(cfg.mqtt.cloud_fallback, bool(self.vrm_token), cfg.mqtt.cloud_after_seconds)
        self._gx_said: tuple | None = None
        self.gx_view: dict | None = None

    def _on_ha_ready(self) -> None:
        """HA broker (re)connected: discovery first so entities exist before
        any state arrives, then the current availability — a retained
        "offline" from the LWT would otherwise stand until the feed changes."""
        online = self._cerbo_online()
        try:
            self.publisher.publish_discovery()
            self.publisher.publish_availability(online)
            self.publisher.publish_cerbo_online(online)
        except Exception:
            log.exception("HA ready publish failed")

    def _on_batteries(self, value: list[dict]) -> None:
        # Before any mapping: an unconfigured or wrongly configured bank is
        # exactly when setup detection is needed.
        self._inventory_tick(value)
        if self.cfg.bank.source == SOURCE_MONITOR:
            bank = parse_battery_monitor(value, self.cfg.bank.monitor_instance)
        else:
            bank = parse_batteries_array(value, self.cfg.packs)
        bank = self._merge_health(bank)
        if not bank.packs:
            log.debug("Batteries array contained no %s",
                      "battery monitor" if bank.source == SOURCE_MONITOR else "mapped packs")
            return
        self.bank = bank
        now = int(time.time())
        self.last_batteries_msg_ts = now
        self._check_system_voltage(bank)

        # 1. throttled persistence
        if now - self.last_sample_ts >= self.cfg.storage.sample_downsample_seconds:
            n = self.db.insert_pack_samples(bank.packs.values())
            self.last_sample_ts = now
            log.debug(
                "wrote %d pack samples; spread=%.1f%% total_current=%.2fA",
                n,
                bank.soc_spread or 0.0,
                bank.total_current,
            )

        # 2. detectors → events (persist + publish)
        try:
            events = self.detectors.evaluate(bank, now)
        except Exception:
            log.exception("detector evaluate failed")
            events = []
        try:
            events += self.cold_charge.evaluate(
                bank, now, self.solar.total_charge_current, self.ac.is_charging_from_ac)
        except Exception:
            log.exception("cold_charge evaluate failed")

        for ev in events:
            self.db.insert_event(ev)
            try:
                self.publisher.publish_event(ev)
            except Exception:
                log.exception("publish_event failed")
            log.info("event: %s/%s %s", ev.severity.value, ev.type, ev.detail)

        # 3. publish bank state
        try:
            self.publisher.publish_bank_state(bank)
            last_full = self.detectors.full_charge._read_int(
                detectors_mod.KV_LAST_FULL_CHARGE
            )
            self.publisher.publish_full_charge_state(
                last_full_charge_ts=last_full,
                days_since=self.detectors.full_charge.days_since_full_charge(now),
            )
        except Exception:
            log.exception("publish_bank_state failed")

    def _on_temperature(self, topic: str, value) -> None:
        """Persist the Cerbo's temperature probes, throttled like the others.

        Instance 24 is the reason this exists. It reads 67 C at 56 A of charge
        current, so it is measuring a joint rather than air, and which joint has
        never been established. Until now it lived only on VRM at 15-minute
        resolution, which is too coarse to correlate against a 30 s current
        trace — the correlation that would identify it.

        Writes every pack of readings on the storage downsample interval, not
        per message: Temperature and RawValue arrive separately and the tree
        updates faster than it needs recording.
        """
        parts = topic.split("/")
        try:
            instance = int(parts[-2])
        except (ValueError, IndexError):
            return
        if value is None:
            return
        try:
            reading = float(value)
        except (TypeError, ValueError):
            return
        field = {"Temperature": "temperature_c", "RawValue": "raw_value"}.get(parts[-1])
        if field is None:
            return
        vals = self.temps.setdefault(instance, {})
        vals[field] = reading
        self.last_temp_msg_ts[instance] = int(time.time())

        # Wait for the reading that matters. RawValue usually lands first, and
        # writing on it alone would put a null temperature in the table for
        # every probe's first row. Same rule _on_solar uses against a
        # half-populated tree at startup.
        if vals.get("temperature_c") is None:
            return

        now = int(time.time())
        if now - self.last_temp_sample_ts.get(instance, 0) < self.cfg.storage.sample_downsample_seconds:
            return
        try:
            self.db.insert_temperature_sample(
                ts=now,
                instance=instance,
                temperature_c=vals.get("temperature_c"),
                raw_value=vals.get("raw_value"),
            )
        except Exception:
            log.exception("insert_temperature_sample failed")
            return
        # Stamped only on a successful write, so a failed insert retries on the
        # next message instead of going quiet for an interval.
        self.last_temp_sample_ts[instance] = now

    def _phone_tick(self) -> None:
        """Take up the owner's phone position when the UI writes a new one
        (cerberus.phonefix, which already decided it is with the van)."""
        path = getattr(self, "config_path", None)
        if path is None:
            return
        try:
            mtime = phonefix.path_for(path).stat().st_mtime_ns
        except FileNotFoundError:
            return
        if mtime == getattr(self, "_phone_mtime", None):
            return
        self._phone_mtime = mtime
        fix = phonefix.read(path)
        if fix is None:
            return
        first = self.location.phone is None
        self.location.phone_fix(fix["lat"], fix["lon"], fix["ts"])
        if first:
            log.info("van position from the owner's phone (via %s)", fix.get("via"))

    def _inventory_tick(self, value: list[dict]) -> None:
        """Record what the GX reports for setup detection (cerberus.detect):
        when it changes, else every REFRESH_SECONDS. Never fatal."""
        try:
            now = int(time.time())
            inv = detect_mod.inventory(now, value, self.pack_health, self.location)
            sig = detect_mod.signature(inv)
            if (sig == getattr(self, "_inventory_sig", None)
                    and now - getattr(self, "_inventory_ts", 0) < detect_mod.REFRESH_SECONDS):
                return
            self._inventory_sig, self._inventory_ts = sig, now
            self.db.set_kv(detect_mod.KV_INVENTORY, json.dumps(inv, separators=(",", ":")))
        except Exception:
            log.exception("setup inventory failed")

    def _on_location(self, topic: str, value) -> None:
        """GPS fix and the GX's time zone; see cerberus.location."""
        before = self.location.gx_timezone
        self.location.update(topic, value)
        if self.location.gx_timezone != before:
            log.info("GX time zone: %s", self.location.gx_timezone)

    def _snapshot_tick(self, online: bool) -> None:
        """Write the live view the UI reads (cerberus.live), every liveness tick.

        Swallows its own failures: the UI losing its live panel must never cost
        the loop that watches the Cerbo.
        """
        try:
            now = int(time.time())
            snap = live_mod.snapshot(
                now, online, self.bank, self.solar, self.ac,
                capacity_fallback_ah=self.cfg.bank.capacity_ah,
                inverter_idle=inverter_idle_mod.status(
                    replace(self.cfg.inverter_idle, tz=self.van_tz()), self.idle_state, now),
                gx=self.gx_view,
            )
            self.db.set_kv(live_mod.KV_SNAPSHOT, live_mod.dumps(snap))
        except Exception:
            log.exception("live snapshot failed")

    def watch_config(self, path: Path) -> None:
        """Restart into new settings when config.yaml, the UI's setup.yaml or
        .env changes (see _config_changed)."""
        self.config_path = path
        self.restart_requested = False
        self._config_mtimes = self._mtimes()
        # The GX's own cable (cerberus.gxport): plugged in while running, restart to try it first.
        self._cable_ready = gxport.cable_ready(gxport.read_status())

    def _mtimes(self) -> tuple:
        return _mtimes(config_files(self.config_path))

    def _config_changed(self) -> bool:
        """True once the settings changed to something that loads: the loop
        then stops and main() re-executes this process with them. A change
        that does not load is logged and ignored, so a bad hand edit never
        takes the collector down."""
        if getattr(self, "config_path", None) is None:
            return False
        if self._gx_cable_plugged_in():
            return True
        now = self._mtimes()
        if now == self._config_mtimes:
            return False
        self._config_mtimes = now
        try:
            cfg_mod.load(self.config_path)
        except Exception as err:      # ConfigError, YAML errors, a half-written file
            log.error("config changed but does not load, keeping the running settings: %s", err)
            return False
        log.warning("config changed; restarting to apply it")
        self.restart_requested = True
        return True

    def _gx_cable_plugged_in(self, status: dict | None = None) -> bool:
        """The GX just came up on the box's own cable: restart so it is tried first (host order is set
        at start). Only on the way up: a pulled cable is handled by failover, and the next start
        leaves the cable out of the order."""
        ready = gxport.cable_ready(gxport.read_status() if status is None else status)
        was, self._cable_ready = getattr(self, "_cable_ready", ready), ready
        cfg = getattr(self, "cfg", None)
        gx_port = getattr(cfg, "gx_port", None)
        if not ready or was or gx_port is None or not gx_port.enabled or not gx_port.dhcp:
            return False
        if cfg.mqtt.hosts and cfg.mqtt.hosts[0] == gx_port.gx_address:
            return False                          # already first
        log.warning("the GX is on the box's own cable now; restarting to read it there")
        self.restart_requested = True
        return True

    def ensure_device_id(self) -> str:
        """A stable identity for this box, created once."""
        current = self.db.get_kv(KV_DEVICE_ID)
        if current:
            return current
        new = str(uuid.uuid4())
        self.db.set_kv(KV_DEVICE_ID, new)
        log.info("device id: %s", new)
        return new

    def _uptime_tick(self) -> None:
        """Leave evidence that the collector was running (see db
        collector_uptime and cerberus.health)."""
        now = int(time.time())
        if now - getattr(self, "last_uptime_ts", 0) >= UPTIME_PERIOD:
            self.last_uptime_ts = now
            self.db.mark_uptime(now)

    def _findings_tick(self) -> None:
        """Number findings as they open and note when they clear
        (cerberus.findings_log), with the same settings the UI uses."""
        now = int(time.time())
        if now - getattr(self, "last_findings_tick_ts", 0) < FINDINGS_TICK_PERIOD:
            return
        self.last_findings_tick_ts = now
        try:
            path = getattr(self, "config_path", None)
            ui = cfg_mod.load_ui(path) if path else cfg_mod.UiConfig()
            found = findings_mod.derive(self.db.conn, findings_mod.settings_for(ui, self.van_tz()), now)
            if path:
                # Stored: findings a stored van trips by design can't open (cerberus.storage).
                open_keys = {r[0] for r in self.db.conn.execute(
                    "SELECT key FROM finding_log WHERE cleared_ts IS NULL")}
                found = storage_mod.quiet(found, open_keys, storage_mod.read(path))
            for what, num, key in findings_log_mod.sync(self.db.conn, found, now):
                log.info("finding #%d %s: %s", num, what, key)
        except Exception:
            log.exception("findings log update failed")

    def _storage_tick(self) -> None:
        """Turn storage-mode changes into dated events, and end storage on a drive.

        KV_STORAGE remembers what was last turned into events ("on:<since>" or "off:<since>"),
        so each period is recorded once, with its real start and end times, even when it began
        and ended while the collector wasn't watching (the box off, then a drive at boot)."""
        path = getattr(self, "config_path", None)
        now = int(time.time())
        if not path or now - getattr(self, "last_storage_tick_ts", 0) < 30:
            return
        self.last_storage_tick_ts = now
        try:
            state = storage_mod.read(path)
            if state.on:
                why = phonefix.moving(self.db.conn, now, self.cfg.bank.charge_on_a)
                if why:
                    state = storage_mod.end(path, now, reason=f"drive: {why}", by="drive")
                    log.info("storage mode ended: %s", why)
            seen = self.db.get_kv(KV_STORAGE) or ""
            mark = f"{'on' if state.on else 'off'}:{state.since}"
            started = {"until": state.until, "online": state.online, "by": state.by}
            ended = {"reason": state.ended_reason, "by": state.by}
            if state.on and not seen.startswith("on:"):
                self.db.insert_event(make_event("storage_started", Severity.INFO, started,
                                                ts=state.since or now))
            elif not state.on and state.since is not None and seen != mark:
                if not seen.startswith("on:"):      # began and ended unwatched: record both
                    self.db.insert_event(make_event("storage_started", Severity.INFO, started, ts=state.since))
                self.db.insert_event(make_event("storage_ended", Severity.INFO, ended,
                                                ts=state.changed_at or now))
            self.db.set_kv(KV_STORAGE, mark)
        except Exception:
            log.exception("storage mode check failed")

    def van_tz(self):
        """The van's time zone for the nightly jobs: config, else GX, else host."""
        return self.location.timezone(self.cfg.timezone)

    def _on_wifi(self, topic: str, value) -> None:
        """Persist the Cerbo's own WiFi signal, throttled like the others.

        Writes only when a SignalStrength is known, and only from messages, so
        nothing is recorded while the Cerbo is off the network: the gap in this
        table lines up with the gap in every other one, and the rows just
        before it show whether the signal sagged first.
        """
        field = topic.rsplit("/", 1)[-1]
        if field == "SignalStrength":
            try:
                self.wifi["signal_strength"] = None if value is None else int(value)
            except (TypeError, ValueError):
                return
        elif field == "State":
            self.wifi["state"] = None if value is None else str(value)
        else:
            return
        self.last_wifi_msg_ts = int(time.time())
        if self.wifi.get("signal_strength") is None:
            return
        now = int(time.time())
        if now - self.last_wifi_sample_ts < self.cfg.storage.sample_downsample_seconds:
            return
        if self.db.insert_cerbo_wifi_sample(
            now, self.wifi.get("signal_strength"), self.wifi.get("state")
        ):
            self.last_wifi_sample_ts = now

    def _on_battery_health(self, topic: str, value) -> None:
        """Cache Soh / Capacity from N/<portal>/battery/<inst>/{Soh,Capacity}.

        These arrive on their own topics, asynchronously and far less often
        than the Batteries array, so they are cached by instance and merged at
        write time rather than triggering a write themselves.
        """
        if value is None:
            return
        parts = topic.split("/")
        try:
            instance = int(parts[-2])
            reading = float(value)
        except (ValueError, IndexError):
            return
        field = "soh" if parts[-1] == "Soh" else "capacity_ah"
        self.pack_health.setdefault(instance, {})[field] = reading

    def _merge_health(self, bank: BankState) -> BankState:
        """Fold cached Soh/Capacity onto each pack by device instance.

        Packs never heard from stay None — an unknown SoH must not be written
        as 0.0, which would read as a dead pack. Same "absent is not zero" rule
        the solar detector depends on.
        """
        if not self.pack_health:
            return bank
        merged = {}
        for pid, pack in bank.packs.items():
            health = self.pack_health.get(pack.instance)
            merged[pid] = (
                replace(pack, soh=health.get("soh"), capacity_ah=health.get("capacity_ah"))
                if health else pack
            )
        return replace(bank, packs=merged)

    def _check_system_voltage(self, bank: BankState) -> None:
        """Warn once if the bank reads outside the configured system voltage.

        Every bank-side alarm level comes from system.nominal_voltage, so a
        24 V bank left on the 12 V default would alarm on nothing and miss
        everything, silently. 0 V readings are a missing value (see
        LowChargeDetector), not evidence either way.
        """
        if getattr(self, "_system_voltage_warned", False):
            return
        prof = self.cfg.system
        off = [p.voltage for p in bank.packs.values()
               if p.voltage >= 5.0 and not prof.plausible(p.voltage)]
        if off:
            self._system_voltage_warned = True
            log.warning(
                "bank reads %.2f V, outside %.1f-%.1f V for a %d V %s system — "
                "check system.nominal_voltage in config.yaml; alarm levels are wrong",
                off[0], prof.plausible_min_v, prof.plausible_max_v,
                prof.nominal_v, prof.chemistry,
            )

    def _check_array_voltage(self) -> None:
        """Warn once if PV reads well above the configured array Voc.

        The solar-open thresholds come from solar.array_voc_v, so a series
        string left on the 20 V default would sit permanently above the
        "sun is up" and "open circuit" levels. 25% of margin, because cold
        panels legitimately run 10-15% over their warm-weather Voc (this rig:
        21.9 V against ~20 V).
        """
        if getattr(self, "_array_voltage_warned", False):
            return
        primary = self.solar.primary
        pv_v = getattr(primary, "pv_voltage", None)
        voc = self.cfg.solar.array_voc_v
        if pv_v is not None and pv_v > voc * ARRAY_VOC_MARGIN:
            self._array_voltage_warned = True
            log.warning(
                "PV reads %.1f V, above %.1f V (array_voc_v %.1f V + %d%%) — check "
                "solar.array_voc_v in config.yaml; solar-open thresholds are wrong",
                pv_v, voc * ARRAY_VOC_MARGIN, voc, round((ARRAY_VOC_MARGIN - 1) * 100),
            )

    def _on_heartbeat(self, value: int) -> None:
        self.last_heartbeat_ts = int(time.time())

    def _on_lan_heartbeat(self, value: int) -> None:
        self.gx.lan_heartbeat()
        self._on_heartbeat(value)

    def _gx_tick(self, now: float | None = None) -> dict:
        """The GX link's state (cerberus.gxlink): probe why it's down, and tell HA when it changes."""
        now = time.time() if now is None else now
        self.gx.cloud_connected = self.cloud is not None and self.cloud.is_connected
        self.gx.maybe_probe(now, self.mqtt.target_ip, self.cfg.mqtt.port, connected=self.mqtt.is_connected)
        view = self.gx.view(now, self._local_down_since, via=gxport.via(self.mqtt.target_ip, getattr(self.cfg, "gx_port", None)))
        said = (view["lan"], view["cause"], view["fallback"], view["via"])
        # The log gets the link going down or up and the fallback's stages; a cause that flips while
        # the link stays down (silent / no_answer, re-probed every minute) is HA's, not the log's.
        logged = (view["lan"], view["fallback"])
        if self._gx_said is not None and logged != self._gx_said[0:3:2]:
            log.warning("GX link: %s%s%s", view["lan"], f", {view['cause']}" if view["cause"] else "",
                        f", cloud fallback {view['fallback']}" if view["fallback"] else "")
        if said != self._gx_said:
            try:
                self.publisher.publish_cerbo_link(view)
            except Exception:
                log.exception("publish_cerbo_link failed")
            self._gx_said = said
        self.gx_view = view
        return view

    def _on_alarm(self, topic: str, value: int | None) -> None:
        alarm_id = parse_alarm_topic(topic)
        if alarm_id is None:
            return
        events = self.alarms.update(alarm_id, value, int(time.time()))
        if events:
            self.fast.on_alarm(alarm_id)
        for ev in events:
            self.db.insert_event(ev)
            try:
                self.publisher.publish_event(ev)
            except Exception:
                log.exception("publish_event(alarm) failed")
            log.info("alarm event: %s/%s %s", ev.severity.value, ev.type, ev.detail)

    def _on_ac(self, topic: str, value) -> None:
        """Fold an AC topic into AcState, then persist/publish on a throttle.

        The AC tree is chatty — Power and Current for every phase, updated
        continuously — so unlike the Batteries array this fires many times a
        second. Folding is cheap; writing is not, so persistence reuses the
        battery downsample interval and publishing gets its own shorter one
        (an AC load needs to show up in HA promptly, but not at wire rate).
        """
        if not self.ac.update(topic, value):
            return
        now = int(time.time())

        # About once a second: this callback fires many times a second.
        if time.monotonic() - self.last_fast_load_ts >= 1.0:
            self.last_fast_load_ts = time.monotonic()
            self.fast.on_load(self.ac.total_consumption_w)

        if now - self.last_ac_publish_ts >= AC_PUBLISH_PERIOD:
            self.last_ac_publish_ts = now
            try:
                self.publisher.publish_ac_state(self.ac)
            except Exception:
                log.exception("publish_ac_state failed")

        if now - self.last_ac_sample_ts >= self.cfg.storage.sample_downsample_seconds:
            consumption = self.ac.total_consumption_w
            input_w = self.ac.total_input_w
            output_w = self.ac.total_output_w
            # Write when something real is known. Two cases qualify:
            #
            #   * a power figure is present — the normal running case;
            #   * every power is null but the inverter state is known, which
            #     is exactly what a switched-off inverter looks like on the
            #     wire. The Cerbo publishes null for every AC power path in
            #     that condition; only vebus/<inst>/State carries a value.
            #
            # Without the second case the table simply stops while the
            # inverter is off, leaving "off" indistinguishable from "the
            # collector wasn't running" — the silent-gap failure mode that has
            # already cost this project two investigations.
            #
            # The original concern still holds and is still handled: the first
            # AC message cannot write a row of nulls, because inverter_state
            # is only set once vebus/<inst>/State has actually arrived.
            if (any(v is not None for v in (consumption, input_w, output_w))
                    or self.ac.inverter_state is not None):
                self.last_ac_sample_ts = now
                try:
                    self.db.insert_ac_sample(
                        ts=now,
                        consumption_w=consumption,
                        input_w=input_w,
                        output_w=output_w,
                        shore_connected=self.ac.shore_connected,
                        inverter_state=self.ac.inverter_state,
                        inverter_dc_voltage=self.ac.dc_voltage,
                        inverter_dc_current=self.ac.dc_current,
                    )
                except Exception:
                    log.exception("insert_ac_sample failed")

    def _on_solar(self, topic: str, value) -> None:
        """Fold a solar topic into SolarState, then persist/publish throttled.

        Same shape as _on_ac: the solarcharger tree updates continuously, so
        folding happens per message but writing does not.
        """
        if not self.solar.update(topic, value):
            return
        now = int(time.time())
        self._check_array_voltage()

        if now - self.last_solar_publish_ts >= SOLAR_PUBLISH_PERIOD:
            self.last_solar_publish_ts = now
            try:
                self.publisher.publish_solar_state(self.solar)
            except Exception:
                log.exception("publish_solar_state failed")

            # Same cadence as the publish — the detector's own sustain window
            # does the debouncing, so there is nothing to gain from running it
            # on every message of the tree.
            try:
                events = self.solar_open_detector.evaluate(self.solar, self.bank, now)
            except Exception:
                log.exception("solar_open_detector evaluate failed")
                events = []
            for ev in events:
                self.db.insert_event(ev)
                try:
                    self.publisher.publish_event(ev)
                except Exception:
                    log.exception("publish_event(solar) failed")
                log.warning("event: %s/%s %s", ev.severity.value, ev.type, ev.detail)

        if now - self.last_solar_sample_ts >= self.cfg.storage.sample_downsample_seconds:
            pv_power = self.solar.total_pv_power
            amps = self.solar.total_charge_current
            primary = self.solar.primary
            # Don't write a row of nulls from the first message to arrive,
            # before the rest of the tree has been seen.
            if pv_power is not None or amps is not None:
                self.last_solar_sample_ts = now
                try:
                    self.db.insert_solar_sample(
                        ts=now,
                        pv_power=pv_power,
                        pv_voltage=primary.pv_voltage if primary else None,
                        charge_current=amps,
                        yield_today_kwh=self.solar.total_yield_today_kwh,
                        state=primary.state if primary else None,
                        error_code=primary.error_code if primary else None,
                        dc_voltage=primary.dc_voltage if primary else None,
                    )
                except Exception:
                    log.exception("insert_solar_sample failed")

    def _carry_forward_tick(self) -> None:
        """Write unchanged on-change topics on the normal sample interval.

        The GX publishes Batteries, temperatures and WiFi only when a value
        changes. Since the keepalive stopped forcing a full republish every
        30 s (PR #10), a quiet night left battery_samples with 2-4 minute holes
        (10-14/15: 1086 of 1440 rows) while the feed was demonstrably alive.
        With the heartbeat fresh, no message means no change, so the last
        value is still the reading. Two limits keep that honest:
          * the caller only runs this while _cerbo_online(), so real outages
            still leave gaps;
          * a topic silent for longer than two full republishes is not merely
            unchanged (each full republish would have resent it), so it stops
            being carried and the gap shows.
        """
        now = int(time.time())
        step = self.cfg.storage.sample_downsample_seconds
        max_quiet = 2 * self.cfg.mqtt.full_republish_seconds + LIVENESS_CHECK_PERIOD

        if (self.bank is not None
                and now - self.last_sample_ts >= step
                and now - self.last_batteries_msg_ts <= max_quiet):
            packs = [replace(p, ts=now) for p in self.bank.packs.values()]
            if self.db.insert_pack_samples(packs):
                self.last_sample_ts = now

        # list(): the paho thread can add a probe mid-iteration.
        for instance, vals in list(self.temps.items()):
            if (vals.get("temperature_c") is not None
                    and now - self.last_temp_sample_ts.get(instance, 0) >= step
                    and now - self.last_temp_msg_ts.get(instance, 0) <= max_quiet):
                try:
                    self.db.insert_temperature_sample(
                        ts=now,
                        instance=instance,
                        temperature_c=vals.get("temperature_c"),
                        raw_value=vals.get("raw_value"),
                    )
                except Exception:
                    log.exception("insert_temperature_sample failed")
                    continue
                self.last_temp_sample_ts[instance] = now

        if (self.wifi.get("signal_strength") is not None
                and now - self.last_wifi_sample_ts >= step
                and now - self.last_wifi_msg_ts <= max_quiet):
            if self.db.insert_cerbo_wifi_sample(
                now, self.wifi.get("signal_strength"), self.wifi.get("state")
            ):
                self.last_wifi_sample_ts = now

    def _cerbo_online(self) -> bool:
        if self.last_heartbeat_ts == 0:
            return False
        return (int(time.time()) - self.last_heartbeat_ts) < HEARTBEAT_STALE_SECONDS

    def run(self) -> None:
        self.ha.start()
        self.mqtt.start()
        # Sync needs who this box is, and where the owner's notes live (Core #43).
        self.syncer.device_id = self.ensure_device_id()
        self.syncer.core_version = healthreport_mod.core_version()
        if getattr(self, "config_path", None):
            from . import notes as notes_mod
            self.syncer.notes_path = notes_mod.path_for(self.config_path)
            self.syncer.config_path = self.config_path
        self.syncer.start()
        # Opt-in box health reports (off unless health_report.enabled).
        self.health_reporter = healthreport_mod.Reporter(
            self.cfg.health_report, self.db, device_id=self.ensure_device_id(),
            db_path=self.cfg.storage.sqlite_path, tz=self.van_tz())
        self.health_reporter.start()
        try:
            while not self.stop_evt.wait(LIVENESS_CHECK_PERIOD):
                online = self._cerbo_online()
                if online != self._was_online:
                    log.warning("Cerbo %s", "online" if online else "offline")
                    try:
                        self.publisher.publish_availability(online)
                        self.publisher.publish_cerbo_online(online)
                    except Exception:
                        log.exception("publish_cerbo_online failed")
                    self._was_online = online
                # Judged on the LAN heartbeat alone: while the VRM fallback delivers, its
                # heartbeats keep `online` true, and a silent LAN session would never be rebuilt.
                if should_force_reconnect(
                    cerbo_online=self.gx.lan_ok(time.time()),
                    ever_saw_heartbeat=self.gx.lan_last is not None,
                    mqtt_connected=self.mqtt.is_connected,
                ):
                    # Safe from here: this is the main loop, not a paho
                    # callback thread, so the loop_stop() join can't deadlock.
                    self.mqtt.force_reconnect("no Cerbo heartbeat")
                if self.cfg.mqtt.cloud_fallback and self.vrm_token:
                    self._cloud_tick()
                if online:
                    self._carry_forward_tick()
                if self.cfg.ble.enabled:
                    self._ble_tick()
                if self.cfg.obd.enabled:
                    self._obd_tick()
                if self.cabin_sensors:
                    self._cabin_tick()
                if self.cfg.weather.enabled:
                    self._weather_tick()
                if self.cfg.vehicle.vin and self.cfg.vehicle.recalls:
                    self._recalls_tick()
                if self.cfg.govee_cloud.enabled and self.govee_api_key:
                    self._govee_cloud_tick()
                if self.cfg.drives.enabled:
                    self._drives_tick()
                self._heater_tick()
                self._inverter_idle_tick(online)
                self.fast.tick()
                self._phone_tick()
                try:
                    self._gx_tick()
                except Exception:
                    log.exception("GX link tick failed")
                self._snapshot_tick(online)
                self._uptime_tick()
                self._findings_tick()
                self._storage_tick()
                if self._config_changed():
                    break
        finally:
            self.syncer.stop()
            self.health_reporter.stop()
            if self.cloud is not None:
                self.cloud.stop()
            self.mqtt.stop()
            self.ha.stop()
            self.db.close()

    def _cloud_tick(self, now: float | None = None) -> None:
        """Run the VRM cloud relay while, and only while, the LAN link is down.

        Down means disconnected, or connected with no fresh LAN heartbeat (the GX's broker
        accepts us but sends nothing). Started once the local link has been down for
        cloud_after_seconds — long enough for host rotation to have had its
        go — and stopped the moment it reconnects, so the two never feed the
        handlers together for more than a tick. Nothing is published to the
        cloud broker; HA keeps getting state only when the local link (and
        its bridge) is up.
        """
        now = time.time() if now is None else now
        # "Up" means the GX's heartbeat is arriving over the LAN, not merely that its broker took
        # our connection: a connected-but-silent GX must start the fallback too (Core #93).
        if self.mqtt.is_connected and self.gx.lan_ok(now):
            self._local_down_since = None
            if self.cloud is not None:
                log.warning("local MQTT back; stopping VRM cloud fallback")
                self.cloud.stop()
                self.cloud = None
                self.gx.cloud_down()
            return
        if self._local_down_since is None:
            self._local_down_since = now
        if (self.cloud is not None
                or now - self._local_down_since < self.cfg.mqtt.cloud_after_seconds
                or now < self._cloud_next_try):
            return
        try:
            email = vrm_cloud.account_email(self.vrm_token)
            ccfg = vrm_cloud.cloud_config(self.cfg.mqtt, self.vrm_token, email)
            self.cloud = CerboMqtt(
                ccfg,
                on_batteries=self._on_batteries,
                on_heartbeat=self._on_heartbeat,
                on_alarm=self._on_alarm,
                on_ac=self._on_ac,
                on_solar=self._on_solar,
                on_battery_health=self._on_battery_health,
                on_temperature=self._on_temperature,
                on_wifi=self._on_wifi,
                on_location=self._on_location,
                on_dc=self._on_dc,
            on_setting=self.settings.on_message if self.settings else None,
                tls_context=vrm_cloud.tls_context(),
                own_topics=False,
                on_any=self.gx.cloud_message,
            )
            self.cloud.start()
            self.gx.cloud_up(now)
            log.warning("local MQTT down %.0fs; VRM cloud fallback started (%s)",
                        now - self._local_down_since, ccfg.host)
        except Exception:
            log.exception("VRM cloud fallback failed to start; retrying in %ds",
                          CLOUD_RETRY_SECONDS)
            self.cloud = None
            self._cloud_next_try = now + CLOUD_RETRY_SECONDS

    def _drives_tick(self) -> None:
        """Record and report drives that have finished since the last check.

        Each finished drive is compared against its baseline (cerberus.drives)
        and becomes one drive_report event: info when normal, warn when
        anything was flagged. The HA automation turns that into a one-line
        phone notification; the full report is a markdown file beside the DB.
        The first run backfills history silently.
        """
        now = int(time.time())
        if now - self.last_drives_tick_ts < DRIVES_TICK_PERIOD:
            return
        self.last_drives_tick_ts = now
        report_dir = Path(self.cfg.drives.report_dir)
        if not report_dir.is_absolute():
            report_dir = Path(self.cfg.storage.sqlite_path).parent / report_dir
        events = []
        try:
            events += drives_mod.process(
                self.db, now, report_dir,
                epochs=self.cfg.drives.baseline_epochs,
                settings=replace(self.cfg.drives.settings, tz=self.van_tz()),
            )
        except Exception:
            log.exception("drive processing failed")
        # Same cadence and baseline epochs: the daily solar-path check is the
        # charge-path counterpart of the per-drive one.
        try:
            events += solar_path_mod.process(
                self.db, now, epochs=self.cfg.drives.baseline_epochs,
                settings=replace(self.cfg.solar_path, tz=self.van_tz()),
            )
        except Exception:
            log.exception("solar path processing failed")
        for ev in events:
            self.db.insert_event(ev)
            try:
                self.publisher.publish_event(ev)
            except Exception:
                log.exception("publish_event failed")
            log.info("event: %s/%s %s", ev.severity.value, ev.type, ev.detail)

    def _heater_tick(self) -> None:
        """Report water-heater runs from the AC load (cerberus.heater).

        heater_on when a run starts, heater_run with its figures when it ends.
        """
        now = int(time.time())
        if now - self.last_heater_tick_ts < HEATER_TICK_PERIOD:
            return
        self.last_heater_tick_ts = now
        try:
            events = heater_mod.process(self.db, now, replace(self.cfg.heater, tz=self.van_tz()))
        except Exception:
            log.exception("heater processing failed")
            return
        for ev in events:
            self.db.insert_event(ev)
            try:
                self.publisher.publish_event(ev)
            except Exception:
                log.exception("publish_event failed")
            log.info("event: %s/%s %s", ev.severity.value, ev.type, ev.detail)

    def _inverter_idle_tick(self, online: bool) -> None:
        """Idle shut-off (cerberus.inverter_idle): feed it the AC readings,
        make the one write it may ask for, record what happened. Runs every
        liveness tick; never fatal to the loop."""
        now = int(time.time())
        try:
            requested = False
            path = getattr(self, "config_path", None)
            req_ts = inverter_idle_mod.read_request(path) if path else None
            if (req_ts is not None and req_ts > self.idle_request_handled
                    and now - req_ts <= inverter_idle_mod.REQUEST_FRESH_SECONDS):
                requested = True
            # Writes go over the local link only; the cloud relay can feed
            # readings while it is down, but never carries a write.
            connected = bool(online and self.mqtt.is_connected)
            load = self.ac.total_consumption_w
            if load is None:
                load = self.ac.total_output_w
            readings = inverter_idle_mod.Readings(
                now=now, load_w=load, mode=self.ac.inverter_mode,
                inverter_state=self.ac.inverter_state,
                shore_connected=self.ac.shore_connected, connected=connected,
                turn_on_requested=requested)
            settings = replace(self.cfg.inverter_idle, tz=self.van_tz())
            d = inverter_idle_mod.decide(settings, self.idle_state, readings)
            if d.write_mode is not None:
                if self.ac.vebus_instance is None:
                    log.warning("idle shut-off: no VE.Bus instance seen; not writing")
                    return
                self.mqtt.write_vebus_mode(self.ac.vebus_instance, d.write_mode)
            # A press is used up once acted on, or once there's nothing for it
            # to do (the inverter isn't in charger-only); kept while the link
            # is down, until it goes stale.
            if requested and (d.write_mode == inverter_idle_mod.MODE_ON
                              or (connected and self.ac.inverter_mode is not None
                                  and self.ac.inverter_mode != inverter_idle_mod.MODE_CHARGER_ONLY)):
                self.idle_request_handled = req_ts
                self.db.set_kv(KV_IDLE_REQUEST, str(req_ts))
            if d.state != self.idle_state:
                self.idle_state = d.state
                self.db.set_kv(inverter_idle_mod.KV_STATE, d.state.to_json())
            for ev in d.events:
                self.db.insert_event(ev)
                try:
                    self.publisher.publish_event(ev)
                except Exception:
                    log.exception("publish_event failed")
                log.info("event: %s/%s %s", ev.severity.value, ev.type, ev.detail)
        except Exception:
            log.exception("inverter idle tick failed")

    def _weather_tick(self) -> None:
        """Fetch outdoor conditions and store them next to the electrical data.

        Deliberately does nothing else — no publish, no detector. This is here
        to accumulate the ambient history that does not exist anywhere else:
        HA's recorder drops weather states after ``purge_keep_days`` and
        weather attributes produce no long-term statistics, so the seasonal
        question ("does load fall as fast as solar does?") has no data behind
        it until this table has a season in it.

        Every failure path is swallowed. A missing weather row is a gap in a
        nice-to-have series; an exception escaping here would take down the
        liveness loop that watches the Cerbo, which is the job that matters.
        """
        now = int(time.time())
        if now - self.last_weather_tick_ts < self.cfg.weather.interval_seconds:
            return
        # Stamp the attempt, not the success: a network failure must not turn
        # into a retry every 5 s against a third-party API.
        self.last_weather_tick_ts = now
        lat, lon, where = self.location.position(
            self.cfg.weather.latitude, self.cfg.weather.longitude, now)
        if where == "config" and lat == 0.0 and lon == 0.0:
            # A new box with no GPS, phone fix or home ZIP yet: there is no
            # "here" to forecast. Say so once, not every 15 minutes.
            if not getattr(self, "_weather_no_position_logged", False):
                self._weather_no_position_logged = True
                log.info("weather waits for a position: set the home ZIP code in Settings")
            return
        try:
            sample = fetch_weather(
                lat,
                lon,
                self.cfg.weather.user_agent,
                timeout=self.cfg.weather.request_timeout_seconds,
            )
        except Exception:
            log.exception("weather fetch raised")
            return
        if sample is None:
            return
        try:
            self.db.insert_weather_sample(
                now,
                air_temp_f=sample.air_temp_f,
                cloud_pct=sample.cloud_pct,
                humidity_pct=sample.humidity_pct,
                wind_mph=sample.wind_mph,
                lat=lat,
                lon=lon,
                position_source=where,
            )
        except Exception:
            log.exception("insert_weather_sample failed")

    def _recalls_tick(self) -> None:
        """Look up NHTSA recalls for the VIN (cerberus.recalls): once a day, an
        hour after a failure, and straight away when the VIN changes. The due
        time comes from the stored result, so a restart doesn't re-ask.

        Same failure isolation as _weather_tick."""
        now = int(time.time())
        if now - getattr(self, "_recalls_tried_ts", 0) < 60:
            return
        vin = self.cfg.vehicle.vin
        try:
            prev = recalls_mod.load(self.db.get_kv(recalls_mod.KV_KEY))
            if not recalls_mod.due(prev, vin, now):
                return
            self._recalls_tried_ts = now
            result = recalls_mod.check(vin, self.cfg.weather.user_agent, prev, now, timeout=10)
            self.db.set_kv(recalls_mod.KV_KEY, json.dumps(result))
            if not result.get("error"):
                log.info("recalls: %d for %s", len(result["recalls"]),
                         " ".join(str(result["vehicle"][k]) for k in ("year", "make", "model")))
        except Exception:
            self._recalls_tried_ts = now
            log.exception("recall check failed")

    def _govee_cloud_tick(self) -> None:
        """Store the cabin sensor's cloud reading, the fallback for BLE range.

        Same failure isolation as _weather_tick: every error is swallowed so a
        third-party API can never take down the loop that watches the Cerbo.
        """
        now = int(time.time())
        g = self.cfg.govee_cloud
        if now - self.last_govee_cloud_tick_ts < g.interval_seconds:
            return
        # Stamp the attempt, not the success — no 5 s retry loop on failure.
        self.last_govee_cloud_tick_ts = now
        try:
            reading = fetch_govee_cloud(
                self.govee_api_key, g.sku, g.device, timeout=g.request_timeout_seconds,
            )
        except Exception:
            log.exception("govee cloud fetch raised")
            return
        if reading is None:
            return
        try:
            self.db.insert_cabin_sample(
                now, g.sensor,
                air_temp_f=reading.air_temp_f,
                humidity_pct=reading.humidity_pct,
                battery_pct=None,
                source="govee_cloud",
            )
        except Exception:
            log.exception("insert_cabin_sample (govee cloud) failed")

    def _on_dc(self, topic: str, value) -> None:
        self.fast.on_dc(topic, value)

    def _on_ha_import(self, topic: str, payload: bytes) -> None:
        """A vehicle snapshot from ha_mqtt.import_topics (cerberus.vehicle).
        Runs on the HA client's thread; Db gives each thread its own
        connection."""
        snap = vehicle_mod.parse_snapshot(payload)
        if snap is None:
            log.warning("ha import: %s is not a vehicle snapshot; ignored", topic)
            return
        ts, source, values = snap
        n = self.db.insert_vehicle_samples(ts, source, values)
        log.debug("ha import: %d values from %s (%s)", n, source, topic)

    def _obd_tick(self) -> None:
        """Read the latest engine row from SQLite and publish it.

        Same sidecar-writes/collector-publishes split as _ble_tick, for the
        same reason: `cerberus.ble` holds the radio and never speaks MQTT.
        Absence is normal and is not an error — the table stops whenever the
        ignition is off or the laptop is out of the van.
        """
        now = int(time.time())
        if now - self.last_obd_tick_ts < OBD_TICK_PERIOD:
            return
        self.last_obd_tick_ts = now
        try:
            sample = self.db.latest_engine_sample(
                max_age_seconds=OBD_FRESHNESS_SECONDS
            )
        except Exception:
            log.exception("latest_engine_sample failed")
            return
        try:
            if sample is None:
                # Once per stop, not every tick: the retained topics hold it.
                if self._engine_live:
                    self.publisher.publish_engine_stale()
                    self._engine_live = False
                return
            self.publisher.publish_engine_state(sample)
            self._engine_live = True
        except Exception:
            log.exception("publish engine state failed")

    def _cabin_tick(self) -> None:
        """Read the newest cabin row per sensor from SQLite and publish it.

        Same sidecar-writes/collector-publishes split as _obd_tick: the BLE
        sidecar and the cloud poller fill cabin_samples, only this process
        talks to HA.
        """
        now = int(time.time())
        if now - self.last_cabin_tick_ts < CABIN_TICK_PERIOD:
            return
        self.last_cabin_tick_ts = now
        try:
            samples = self.db.latest_cabin_per_sensor(
                max_age_seconds=CABIN_FRESHNESS_SECONDS
            )
        except Exception:
            log.exception("latest_cabin_per_sensor failed")
            return
        try:
            self.publisher.publish_cabin_state(samples)
        except Exception:
            log.exception("publish_cabin_state failed")

    def _ble_tick(self) -> None:
        """Read latest BLE samples from SQLite, publish derived stats, run the
        cell-imbalance detector. Runs at the same cadence as the liveness
        loop; cheap (one query per pack)."""
        now = int(time.time())
        if now - self.last_ble_tick_ts < BLE_TICK_PERIOD:
            return
        self.last_ble_tick_ts = now
        try:
            samples = self.db.latest_ble_per_pack(max_age_seconds=BLE_FRESHNESS_SECONDS)
        except Exception:
            log.exception("latest_ble_per_pack failed")
            return
        if not samples:
            return
        try:
            self.publisher.publish_ble_state(samples)
        except Exception:
            log.exception("publish_ble_state failed")
        cells = {pid: s.cells_mv for pid, s in samples.items() if s.cells_mv}
        if not cells:
            return
        try:
            events = self.cell_detector.evaluate(cells, now)
        except Exception:
            log.exception("cell_detector evaluate failed")
            return
        for ev in events:
            self.db.insert_event(ev)
            try:
                self.publisher.publish_event(ev)
            except Exception:
                log.exception("publish_event(cell) failed")
            log.info("event: %s/%s %s", ev.severity.value, ev.type, ev.detail)

    def shutdown(self, *_args) -> None:
        log.info("shutdown signal received")
        self.stop_evt.set()


def config_files(config_path: Path) -> tuple[Path, ...]:
    """What the settings are made of: config.yaml, the UI's setup.yaml, and
    .env (the Cerbo password, which first-run setup and the UI can change)."""
    return (config_path, cfg_mod.setup_path(config_path), envfile.path_for(config_path))


def _mtimes(paths) -> tuple:
    out = []
    for p in paths:
        try:
            out.append(p.stat().st_mtime_ns)
        except FileNotFoundError:
            out.append(None)
    return tuple(out)


def reexec(config_path: Path, module: str = "cerberus") -> None:
    """Replace this process with a fresh collector: same PID and arguments,
    so launchd / systemd keep supervising it. The environment is inherited,
    so a password changed in .env since this process started is copied in
    first, or the stale one would win (envfile.mqtt_password)."""
    pw = envfile.read(envfile.path_for(config_path)).get(envfile.MQTT_PASSWORD)
    if pw:
        os.environ[envfile.MQTT_PASSWORD] = pw
    os.execv(sys.executable, [sys.executable, "-m", module, *sys.argv[1:]])


def wait_for_config(config_path: Path, reason: Exception, poll_s: float = 5.0,
                    stop=None, waiting: str | None = None) -> bool:
    """A box not set up yet (or with a config that doesn't load) waits here
    instead of exiting, so the service manager doesn't restart it in a loop.
    True once the settings change into something that loads."""
    if waiting:
        log.warning(waiting)
    elif str(reason) == cfg_mod.NOT_SET_UP or isinstance(reason, FileNotFoundError):
        log.warning("waiting for first-run setup: open the Cerberus UI's Settings to connect the Cerbo")
    else:
        log.error("config error, waiting for it to be fixed: %s", reason)
    stop = stop or threading.Event()
    files = config_files(config_path)
    seen = _mtimes(files)
    while not stop.wait(poll_s):
        now = _mtimes(files)
        if now == seen:
            continue
        seen = now
        try:
            cfg_mod.load(config_path)
        except Exception as err:          # still incomplete: setup writes several files
            log.info("settings changed but don't load yet: %s", err)
            continue
        log.warning("settings now load; starting")
        return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(prog="cerberus")
    parser.add_argument("--config", default="config.yaml", type=Path)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    setup_logging(args.log_level, service="cerberus")

    try:
        cfg = cfg_mod.load(args.config)
    except (cfg_mod.ConfigError, FileNotFoundError, yaml.YAMLError) as e:
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        if wait_for_config(args.config, e, stop=stop):
            reexec(args.config)
        return 0

    # The GX's own cable (cerberus.gxport): its address first while the port is set up.
    cfg = gxport.with_gx_port(cfg, gxport.read_status())
    app = Cerberus(cfg)
    app.watch_config(args.config)
    app.ensure_device_id()
    signal.signal(signal.SIGINT, app.shutdown)
    signal.signal(signal.SIGTERM, app.shutdown)
    log.info("Cerberus starting (M2)")
    # The restart marker cerberus.health uses to tell "restarted after being
    # off" from "was asleep". Stored only; not published as a notification.
    app.db.insert_event(make_event("collector_started", Severity.INFO, {}))
    app.run()
    log.info("Cerberus stopped")
    if app.restart_requested:
        reexec(args.config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
