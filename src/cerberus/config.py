from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

import yaml

from . import detectors as detectors_mod
from . import drives as drives_mod
from . import envfile as envfile_mod
from . import fastcapture as fastcapture_mod
from . import geocode as geocode_mod
from . import heater as heater_mod
from . import inverter_idle as inverter_idle_mod
from . import location as location_mod
from . import model as model_mod
from . import gxport as gxport_mod
from . import wifiap as wifiap_mod
from . import obd as obd_mod
from . import profile as profile_mod
from . import recalls as recalls_mod
from . import solar_path as solar_path_mod


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class MqttConfig:
    host: str                       # primary host (== hosts[0]) — kept for logging/compat
    hosts: tuple[str, ...]          # ordered failover list
    port: int
    portal_id: str
    username: str
    password: str
    keepalive_publish_seconds: int
    primary_topic: str
    publish_namespace: str
    ha_discovery_prefix: str
    # How often a periodic keepalive may ask the GX for a full republish. The
    # other keepalives carry suppress-republish. See CerboMqtt._keepalive_loop.
    full_republish_seconds: int = 300
    # VRM cloud MQTT relay as a last resort (cerberus.vrm_cloud). Started only
    # after the local feed has been down cloud_after_seconds, and only when
    # VRM_TOKEN is set; stopped the moment the local link is back.
    cloud_fallback: bool = False
    cloud_after_seconds: int = 180


@dataclass(frozen=True)
class StorageConfig:
    sqlite_path: str
    sample_downsample_seconds: int


@dataclass(frozen=True)
class SyncConfig:
    enabled: bool
    target_url: str
    auth_token: str
    batch_size: int
    interval_seconds: int
    request_timeout_seconds: int
    # What to send (Core #43). The default is what sync always sent; BETA_SYNC_TABLES is the beta set.
    tables: tuple = ("battery_samples", "events")
    # Positions never leave the box unless this is on (weather's lat/lon, and any lat/lon in JSON).
    share_position: bool = False
    # Events and findings go out this often, ahead of everything else.
    prompt_seconds: int = 30
    # A metered link (a phone plan, roaming): samples go 4x less often and high-rate tables wait.
    metered: bool = False


# The beta's opt-in set (beta agreement): findings and events first, then the data detectors and
# Co-Pilot need. High-rate tables (cell_samples, pack_ble_samples) stay on the box unless added.
BETA_SYNC_TABLES = ("events", "finding_log", "battery_samples", "solar_samples", "solar_days", "drives",
                    "ac_samples", "cabin_samples", "temperature_samples", "device_settings", "weather_samples",
                    "collector_uptime", "cerbo_wifi_samples")
HIGH_RATE_SYNC_TABLES = ("cell_samples", "pack_ble_samples", "obd_samples")


@dataclass(frozen=True)
class VehicleConfig:
    """The vehicle itself. With a VIN, Cerberus looks up NHTSA safety recalls
    for its make, model and year once a day (cerberus.recalls)."""
    vin: str | None = None
    recalls: bool = True


@dataclass(frozen=True)
class SupportConfig:
    """Who provides support for this box, so Settings can say when support access is on
    (Core #48). All optional; absent means nothing is shown."""
    tailnet: str = ""          # the support provider's tailnet, e.g. example-support.ts.net
    provider: str = ""         # their name, as the owner knows them
    contact: str = ""          # how to reach them to end access


@dataclass(frozen=True)
class HealthReportConfig:
    """Opt-in box health reports (cerberus.healthreport). Off by default: the
    open core sends nothing unless this is configured."""
    enabled: bool = False
    target_url: str = ""
    auth_token: str = ""
    interval_seconds: int = 900
    request_timeout_seconds: int = 10


@dataclass(frozen=True)
class BleConfig:
    enabled: bool
    pack_addresses: Mapping[int, str]
    cabin_sensors: Mapping[str, str]
    cabin_sample_seconds: int
    sample_downsample_seconds: int
    reconnect_backoff_seconds: int
    # Bounds BleakClient.connect(), which on macOS can wait forever on an
    # address CoreBluetooth cannot resolve — bleak's own timeout does not cover
    # it. Default 60 s from the log: out-of-range failures land at exactly
    # 30.0 s, but a *successful* pack connect has taken 33.3 s (2026-09-21
    # 14:35:42 -> 14:36:15), so a successful connect can outlast bleak's own
    # discovery timeout. Anything at or below 30 s would have killed that one.
    connect_timeout_seconds: float = 60.0
    # Lithionics ACR (alternator charge relay). Empty = not collected. Same
    # FFE0/FFE1 transport as the packs, but it holds a fourth connection.
    acr_address: str = ""
    # A frame is written whenever an unmapped field changes (contactor events
    # land at the ACR's ~1 s resolution), else at most this often.
    acr_sample_seconds: int = 30
    # `$LIST` is sent on each ACR connect and then this often; 0 = never.
    # Read-only: the reply is stored in acr_settings.
    acr_settings_seconds: int = 86400
    # Settings the owner expects, by their `$LIST` name in the ACR's units,
    # e.g. {"House Full Voltage": 1420}. A read that differs raises
    # acr_settings_unexpected (a finding); empty = no check.
    acr_expect: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ObdConfig:
    enabled: bool
    address: str
    write_char: str
    notify_char: str
    poll_seconds: int
    # Two separate command timeouts because ATZ (full adapter reset) is by far
    # the slowest command in the sequence and a per-PID timeout long enough for
    # it would stall the whole poll cycle whenever the ignition is off.
    command_timeout_seconds: float
    init_timeout_seconds: float
    # Bounds the CONNECT, which is a separate problem from either. Verified
    # 2026-09-30: BleakClient.connect() against an address CoreBluetooth cannot
    # resolve never returns on macOS — it does not honour bleak's own discovery
    # timeout — so without an explicit bound a shutdown blocks forever waiting
    # on a connect that will never finish. Shares BleConfig's 60 s default and
    # its reasoning: the 33.3 s successful connect that sets the floor is a
    # property of this CoreBluetooth stack, not of the pack radios.
    connect_timeout_seconds: float
    reconnect_backoff_seconds: int
    # Engine-off behaviour. The adapter lives on the chassis battery's OBD
    # port and stays plugged in, so a parked van must not be kept awake by it.
    # Once this many consecutive poll cycles come back empty the sidecar
    # disconnects (letting the adapter sleep) and only reconnects every
    # parked_probe_seconds, asking for ATRV rather than a PID — the adapter
    # answers that itself, with no traffic on the vehicle bus. Polling resumes
    # when ATRV reads at least running_volts, i.e. the alternator is charging.
    parked_after_empty_polls: int = 3
    parked_probe_seconds: int = 300
    running_volts: float = 13.3
    # Manufacturer-specific reads (Mercedes UDS service 22) beyond the standard
    # PIDs, one obd_mod.RequestSpec per obd.extra entry. See config.yaml.
    extra: tuple = ()


def _load_obd_extra(entries) -> tuple:
    """Parse obd.extra into RequestSpecs, failing loudly at startup.

    These are hand-entered from sniffing sessions, so typos are expected: a
    bad formula, unknown tier or duplicate name raises here instead of quietly
    logging None for every drive.
    """
    if not isinstance(entries, list):
        raise ConfigError("obd.extra must be a list")
    specs = []
    seen = {s.name for s in obd_mod.STANDARD_CATALOG}
    for i, e in enumerate(entries):
        where = f"obd.extra[{i}]"
        if not isinstance(e, dict):
            raise ConfigError(f"{where} must be a mapping")
        missing = [k for k in ("name", "request", "unit", "formula") if k not in e]
        if missing:
            raise ConfigError(f"{where} is missing {', '.join(missing)}")
        name = str(e["name"]).strip()
        if name in seen:
            raise ConfigError(f"{where}: name {name!r} is already used")
        seen.add(name)
        request = str(e["request"]).strip().upper()
        if not re.fullmatch(r"(?:[0-9A-F]{2})+", request):
            raise ConfigError(f"{where}: request {request!r} must be hex bytes, e.g. 22F190")
        tier = str(e.get("tier", "medium"))
        if tier not in obd_mod.TIERS:
            raise ConfigError(f"{where}: tier must be one of {', '.join(obd_mod.TIERS)}")
        header = e.get("header")
        receive = e.get("receive")
        for key, val in (("header", header), ("receive", receive)):
            if val is not None and not re.fullmatch(r"[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8}", str(val)):
                raise ConfigError(f"{where}: {key} {val!r} must be a 3-, 6- or 8-digit hex CAN ID")
        try:
            obd_mod.compile_formula(str(e["formula"]))
        except obd_mod.FormulaError as err:
            raise ConfigError(f"{where}: {err}") from None
        specs.append(obd_mod.RequestSpec(
            name=name, request=request, unit=str(e["unit"]),
            formula=str(e["formula"]), tier=tier,
            header=None if header is None else str(header).upper(),
            receive=None if receive is None else str(receive).upper(),
            min_value=None if e.get("min") is None else float(e["min"]),
            max_value=None if e.get("max") is None else float(e["max"]),
        ))
    return tuple(specs)


@dataclass(frozen=True)
class WeatherConfig:
    enabled: bool
    latitude: float
    longitude: float
    user_agent: str
    interval_seconds: int
    request_timeout_seconds: int
    # The home ZIP the latitude/longitude were looked up from (cerberus.geocode);
    # informational, the position is what weather uses.
    zip_code: str | None = None


@dataclass(frozen=True)
class GoveeCloudConfig:
    enabled: bool
    # Which cabin_samples.sensor name the cloud rows land under. Same name as
    # the BLE mapping so both sources describe one sensor; `source` tells
    # them apart.
    sensor: str
    sku: str
    device: str
    interval_seconds: int
    request_timeout_seconds: int


@dataclass(frozen=True)
class DrivesConfig:
    enabled: bool
    # Where per-drive markdown reports go. Relative paths resolve against the
    # database's directory, so the soak layout puts them in soak/data/reports.
    report_dir: str
    # YYYY-MM-DD dates of hardware changes; see baseline.DEFAULT_EPOCHS.
    baseline_epochs: tuple[str, ...]
    # Joint-probe instance and limits; see drives.Settings.
    settings: drives_mod.Settings = drives_mod.DEFAULT_SETTINGS


@dataclass(frozen=True)
class VictronConfig:
    # Record the Victron settings the GX publishes (cerberus.device_settings).
    record_settings: bool = True
    # {path after "N/<portal>/": value} the owner set; a differing value is a
    # finding. Empty = no check.
    expect: dict = field(default_factory=dict)


@dataclass(frozen=True)
class HaMqttConfig:
    """Home Assistant's own broker, where Cerberus publishes state, events and
    discovery (cerberus.ha_mqtt). Not the Cerbo.

    Optional: the Cerberus UI is the product's UI, so a new install leaves it
    off; this van, which runs HA, turns it on in config.yaml."""
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 1883
    # Topics on the same broker carrying vehicle values to record, each a JSON
    # snapshot {"ts", "source", "values": {name: number}} (cerberus.vehicle).
    # Empty: nothing is imported.
    import_topics: tuple[str, ...] = ()


@dataclass(frozen=True)
class BankConfig:
    """Where bank figures come from; see model.BankState.source."""
    source: str = model_mod.SOURCE_PACKS
    # SOURCE_MONITOR only: the monitor's battery instance. None = whichever
    # service the GX marks active_battery_service.
    monitor_instance: int | None = None
    # Rated bank capacity, for when the BMS / monitor does not report one.
    capacity_ah: float | None = None
    # Derived, not set: battery_samples rows per whole-bank sample.
    pack_count: int = 1
    # Net charge current (bank current minus solar) above which another
    # charger is on: the engine, shore or a generator. Used by the solar-path
    # check, the solar-open guard and the UI's "is it moving" test. Unset, it
    # is derived as today from drives.engine_charge_a: max(5, 10% of it), so
    # 20 A at 200 A. Drive detection keeps its own engine-based threshold.
    charge_on_a: float = 20.0


@dataclass(frozen=True)
class SolarArrayConfig:
    """The PV array, which sizes the solar-open thresholds; see
    detectors.solar_open_thresholds."""
    # Open-circuit voltage of the whole array as measured in full sun:
    # one panel's for parallel wiring, times the panel count in series.
    array_voc_v: float = detectors_mod.ARRAY_VOC_V
    array_w: float = detectors_mod.ARRAY_W


@dataclass(frozen=True)
class Config:
    mqtt: MqttConfig
    storage: StorageConfig
    sync: SyncConfig
    packs: Mapping[str, int]
    thresholds: Mapping[str, float]
    full_charge: Mapping[str, float]
    ble: BleConfig
    weather: WeatherConfig
    obd: ObdConfig
    govee_cloud: GoveeCloudConfig
    drives: DrivesConfig
    ha_mqtt: HaMqttConfig = HaMqttConfig()
    solar_path: solar_path_mod.Settings = solar_path_mod.DEFAULT_SETTINGS
    heater: heater_mod.Settings = heater_mod.DEFAULT_SETTINGS
    fast_capture: fastcapture_mod.Settings = fastcapture_mod.Settings()
    bank: BankConfig = BankConfig()
    system: profile_mod.VoltageProfile = profile_mod.DEFAULT_PROFILE
    solar: SolarArrayConfig = SolarArrayConfig()
    # IANA zone overriding the GX's own setting; see location.VanLocation.
    timezone: str | None = None
    # How the screens and findings show temperatures (system.temperature_unit).
    temperature_unit: str = "F"
    victron: VictronConfig = VictronConfig()
    inverter_idle: inverter_idle_mod.Settings = inverter_idle_mod.DEFAULT_SETTINGS
    health_report: HealthReportConfig = HealthReportConfig()
    support: SupportConfig = SupportConfig()
    vehicle: VehicleConfig = VehicleConfig()
    # The box's own Wi-Fi network (cerberus.wifiap, Core #53): on by default; run by its own root service.
    wifi_ap: wifiap_mod.Settings = wifiap_mod.Settings()
    # The GX on the box's second Ethernet port (cerberus.gxport, Core #53): on by default; its own root service.
    gx_port: gxport_mod.Settings = gxport_mod.Settings()


def _parse_vehicle(raw: dict) -> VehicleConfig:
    v = raw.get("vehicle") or {}
    if not isinstance(v, dict):
        raise ConfigError("vehicle must be a section, e.g. vehicle: {vin: ...}")
    vin_raw = v.get("vin")
    vin = None
    if vin_raw is not None and str(vin_raw).strip():
        vin = recalls_mod.normalize_vin(str(vin_raw))
        if vin is None:
            raise ConfigError(f"vehicle.vin: {str(vin_raw).strip()!r} is not a VIN "
                              "(17 letters and digits, no I, O or Q)")
    return VehicleConfig(vin=vin, recalls=_parse_bool(v.get("recalls", True), "vehicle.recalls"))


def _parse_support(raw: dict) -> SupportConfig:
    s = raw.get("support") or {}
    if not isinstance(s, dict):
        raise ConfigError("support must be a section with tailnet, provider and contact.")
    return SupportConfig(tailnet=str(s.get("tailnet") or "").strip(),
                         provider=str(s.get("provider") or "").strip(),
                         contact=str(s.get("contact") or "").strip())


def _parse_sync_tables(value) -> tuple:
    """sync.tables: a list of table names, or "beta" for the beta's opt-in set."""
    from .db import Db
    if value is None:
        return ("battery_samples", "events")
    if value == "beta":
        return BETA_SYNC_TABLES
    if not isinstance(value, list) or not value:
        raise ConfigError('sync.tables must be a list of table names, or "beta".')
    unknown = [t for t in value if t not in Db.SYNC_KEYS]
    if unknown:
        raise ConfigError(f"sync.tables: can't sync {', '.join(map(str, unknown))} "
                          f"(syncable: {', '.join(Db.SYNC_KEYS)}).")
    return tuple(dict.fromkeys(str(t) for t in value))


def _parse_health_report(raw: dict, store=None) -> HealthReportConfig:
    """health_report: off unless enabled, with an https target (or a local one
    for testing). The token is a secret: CERBERUS_HEALTH_TOKEN wins."""
    h = raw.get("health_report") or {}
    cfg = HealthReportConfig(
        enabled=_parse_bool(h.get("enabled", False), "health_report.enabled"),
        target_url=str(h.get("target_url") or "").strip(),
        auth_token=_token("CERBERUS_HEALTH_TOKEN", store, "health_report_token", str(h.get("auth_token") or "")),
        interval_seconds=int(h.get("interval_seconds", 900)),
        request_timeout_seconds=int(h.get("request_timeout_seconds", 10)),
    )
    if cfg.interval_seconds < 60:
        raise ConfigError("health_report.interval_seconds must be at least 60.")
    if cfg.enabled:
        if not cfg.target_url:
            raise ConfigError("health_report.enabled is true but health_report.target_url is empty.")
        local = re.match(r"http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?/", cfg.target_url + "/")
        if not (cfg.target_url.startswith("https://") or local):
            raise ConfigError("health_report.target_url must be https:// (http only for localhost).")
    return cfg


TEMPERATURE_UNITS = ("F", "C")


def _parse_temperature_unit(raw: dict) -> str:
    """system.temperature_unit: F (default) or C, for every temperature the
    owner sees. Storage and thresholds stay in their own units."""
    unit = (raw.get("system") or {}).get("temperature_unit")
    if unit is None or str(unit).strip() == "":
        return "F"
    unit = str(unit).strip().lstrip("°").upper()
    if unit not in TEMPERATURE_UNITS:
        raise ConfigError(f"system.temperature_unit: must be F or C, got {unit!r}")
    return unit


def _parse_timezone(raw: dict) -> str | None:
    name = (raw.get("system") or {}).get("timezone")
    if name is None or str(name).strip() == "":
        return None
    name = str(name).strip()
    try:
        location_mod.ZoneInfo(name)
    except (location_mod.ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"system.timezone: unknown IANA zone {name!r}") from None
    return name


def _parse_solar_array(raw: dict) -> SolarArrayConfig:
    so = raw.get("solar") or {}
    try:
        arr = SolarArrayConfig(
            array_voc_v=float(so.get("array_voc_v", detectors_mod.ARRAY_VOC_V)),
            array_w=float(so.get("array_w", detectors_mod.ARRAY_W)),
        )
    except (TypeError, ValueError) as err:
        raise ConfigError(f"solar: {err}") from None
    if arr.array_voc_v <= 0 or arr.array_w <= 0:
        raise ConfigError("solar: array_voc_v and array_w must be positive")
    return arr


def _parse_system(raw: dict) -> profile_mod.VoltageProfile:
    sy = raw.get("system") or {}
    try:
        return profile_mod.profile(
            nominal_v=int(sy.get("nominal_voltage", 12)),
            chemistry=str(sy.get("chemistry", profile_mod.LIFEPO4)).strip().lower(),
        )
    except (TypeError, ValueError) as err:
        raise ConfigError(f"system: {err}") from None


# met.no asks for an identifying User-Agent with contact information; a
# project website qualifies. An install that fetches a lot should set its own.
DEFAULT_WEATHER_UA = "Cerberus/0.1 (van electrical monitor; +https://github.com/kishg/Cerberus-Core)"


def _parse_bool(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    v = str(value).strip().lower()
    if v in ("true", "yes", "on", "1"):
        return True
    if v in ("false", "no", "off", "0", ""):
        return False
    raise ConfigError(f"{name}: expected true or false (got {value!r})")


def _parse_def_low_pct(raw: dict) -> float:
    """thresholds.def_low_pct: the AdBlue level that opens the def_low
    finding. Default 20; owners who keep the tank fuller set it higher."""
    value = (raw.get("thresholds") or {}).get("def_low_pct", 20)
    try:
        pct = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"thresholds.def_low_pct: {value!r} is not a number") from None
    if not 0 < pct < 100:
        raise ConfigError(f"thresholds.def_low_pct must be between 0 and 100 (got {value})")
    return pct


def _parse_service_due_mi(raw: dict) -> float:
    """thresholds.service_due_mi: miles before the chassis's service countdown
    reaches zero at which the service_due finding opens. Default 500."""
    value = (raw.get("thresholds") or {}).get("service_due_mi", 500)
    try:
        mi = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"thresholds.service_due_mi: {value!r} is not a number") from None
    if mi <= 0:
        raise ConfigError(f"thresholds.service_due_mi must be positive (got {value})")
    return mi


def _parse_zip(value) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return geocode_mod.normalize_zip(value)
    except geocode_mod.GeocodeError as err:
        raise ConfigError(f"weather.zip_code: {err}") from None


def _parse_packs(raw: dict) -> dict[str, int]:
    """uc token -> pack id; ids positive and one per pack."""
    pk = raw.get("packs") or {}
    if not isinstance(pk, dict):
        raise ConfigError("packs must map uc<NNN> tokens to pack ids")
    try:
        packs = {str(k): int(v) for k, v in pk.items()}
    except (TypeError, ValueError):
        raise ConfigError("packs: every pack id must be an integer") from None
    if any(v < 1 for v in packs.values()) or len(set(packs.values())) != len(packs):
        raise ConfigError("packs: pack ids must be positive and different")
    return packs


def _parse_bank(raw: dict) -> BankConfig:
    b = raw.get("bank") or {}
    source = str(b.get("source", model_mod.SOURCE_PACKS))
    if source not in model_mod.BANK_SOURCES:
        raise ConfigError(
            f"bank.source must be one of {', '.join(model_mod.BANK_SOURCES)} (got {source!r})"
        )
    instance = b.get("monitor_instance")
    try:
        instance = None if instance is None else int(instance)
    except (TypeError, ValueError):
        raise ConfigError(f"bank.monitor_instance: {instance!r} is not an integer") from None
    cap = b.get("capacity_ah")
    try:
        cap = None if cap is None else float(cap)
    except (TypeError, ValueError):
        raise ConfigError(f"bank.capacity_ah: {cap!r} is not a number") from None
    if cap is not None and cap <= 0:
        raise ConfigError(f"bank.capacity_ah must be positive (got {cap})")
    pack_ids = set((raw.get("packs") or {}).values())
    charge_on = b.get("charge_on_a")
    if charge_on is None:
        engine_a = (raw.get("drives") or {}).get("engine_charge_a", drives_mod.ENGINE_CHARGE_A)
        try:
            charge_on = max(drives_mod.CHARGE_ON_FLOOR_A, drives_mod.CHARGE_ON_FRAC * float(engine_a))
        except (TypeError, ValueError):
            charge_on = BankConfig.charge_on_a      # drives.engine_charge_a reports its own error
    try:
        charge_on = float(charge_on)
    except (TypeError, ValueError):
        raise ConfigError(f"bank.charge_on_a: {charge_on!r} is not a number") from None
    if charge_on <= 0:
        raise ConfigError(f"bank.charge_on_a must be positive (got {charge_on})")
    return BankConfig(
        source=source, monitor_instance=instance, capacity_ah=cap,
        pack_count=1 if source == model_mod.SOURCE_MONITOR else max(1, len(pack_ids)),
        charge_on_a=charge_on,
    )


def _parse_drives(raw: dict, prof: profile_mod.VoltageProfile,
                  bank: BankConfig) -> DrivesConfig:
    d_raw = raw.get("drives") or {}
    instance = d_raw.get("joint_temp_instance")
    try:
        settings = drives_mod.Settings(
            joint_temp_instance=None if instance is None else int(instance),
            joint_limit_c=float(d_raw.get("joint_limit_c", drives_mod.ABS_JOINT_C)),
            joint_cold_c=float(d_raw.get("joint_cold_c", drives_mod.JOINT_COLD_C)),
            peak_limit_v=prof.peak_limit_v,
            over_request_v=prof.over_request_v,
            bulk_max_v=prof.bulk_max_v,
            pack_count=bank.pack_count,
            engine_charge_a=float(d_raw.get("engine_charge_a", drives_mod.ENGINE_CHARGE_A)),
            capacity_ah=bank.capacity_ah,
        )
    except (TypeError, ValueError) as err:
        raise ConfigError(f"drives: {err}") from None
    if settings.engine_charge_a <= 0:
        raise ConfigError(
            f"drives.engine_charge_a must be positive (got {settings.engine_charge_a})")
    drives = DrivesConfig(
        enabled=bool(d_raw.get("enabled", True)),
        report_dir=str(d_raw.get("report_dir", "reports")),
        baseline_epochs=tuple(str(e) for e in (d_raw.get("baseline_epochs") or [])),
        settings=settings,
    )
    for e in drives.baseline_epochs:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", e):
            raise ConfigError(f"drives.baseline_epochs: {e!r} is not YYYY-MM-DD")
    return drives


def _parse_solar_path(raw: dict, prof: profile_mod.VoltageProfile,
                      bank: BankConfig) -> solar_path_mod.Settings:
    sp = raw.get("solar_path") or {}
    try:
        settings = solar_path_mod.Settings(
            absorption_v=float(sp.get("absorption_v", prof.absorption_v)),
            path_limit_mohm=float(sp.get("path_limit_mohm", solar_path_mod.ABS_PATH_MOHM)),
            process_after_hour=int(sp.get("process_after_hour",
                                          solar_path_mod.PROCESS_AFTER_HOUR)),
            pack_count=bank.pack_count,
            charge_on_a=bank.charge_on_a,
        )
    except (TypeError, ValueError) as err:
        raise ConfigError(f"solar_path: {err}") from None
    if not 0 <= settings.process_after_hour <= 23:
        raise ConfigError(
            f"solar_path.process_after_hour must be 0-23 (got {settings.process_after_hour})"
        )
    return settings


def _parse_fast_capture(raw: dict, heater: heater_mod.Settings) -> fastcapture_mod.Settings:
    """fast_capture: on by default; "heavy load" is the heater rule."""
    r = raw.get("fast_capture") or {}
    d = fastcapture_mod.Settings()
    try:
        s = fastcapture_mod.Settings(
            enabled=_parse_bool(r.get("enabled", d.enabled), "fast_capture.enabled"),
            pre_seconds=float(r.get("pre_seconds", d.pre_seconds)),
            post_seconds=float(r.get("post_seconds", d.post_seconds)),
            min_interval_seconds=float(r.get("min_interval_seconds", d.min_interval_seconds)),
            retention_days=float(r.get("retention_days", d.retention_days)),
            on_delta_w=heater.on_delta_w, off_delta_w=heater.off_delta_w,
            baseline_max_w=heater.baseline_max_w,
            default_baseline_w=heater.default_baseline_w,
        )
    except (TypeError, ValueError) as err:
        raise ConfigError(f"fast_capture: {err}") from None
    if s.pre_seconds < 0 or s.post_seconds < 0 or s.min_interval_seconds < 0 or s.retention_days <= 0:
        raise ConfigError("fast_capture: seconds can't be negative, retention_days must be > 0")
    return s


def _parse_wifi_ap(raw: dict) -> wifiap_mod.Settings:
    try:
        return wifiap_mod.settings_from(raw)
    except wifiap_mod.WifiError as err:
        raise ConfigError(str(err)) from None


def _parse_gx_port(raw: dict) -> gxport_mod.Settings:
    try:
        return gxport_mod.settings_from(raw)
    except gxport_mod.GxPortError as err:
        raise ConfigError(str(err)) from None


def _parse_inverter_idle(raw: dict) -> inverter_idle_mod.Settings:
    """inverter_idle: off unless the owner turns it on (cerberus.inverter_idle)."""
    m = inverter_idle_mod
    h = raw.get("inverter_idle") or {}
    try:
        settings = m.Settings(
            enabled=_parse_bool(h.get("enabled", False), "inverter_idle.enabled"),
            threshold_w=float(h.get("threshold_w", m.THRESHOLD_W)),
            minutes=float(h.get("minutes", m.MINUTES)),
            hold_minutes=float(h.get("hold_minutes", m.HOLD_MINUTES)),
            morning_on=m.parse_hhmm(h.get("morning_on", m.MORNING_ON), "inverter_idle.morning_on"),
            quiet_start=m.parse_hhmm(h.get("quiet_start"), "inverter_idle.quiet_start"),
            quiet_end=m.parse_hhmm(h.get("quiet_end"), "inverter_idle.quiet_end"),
        )
    except (TypeError, ValueError) as err:
        raise ConfigError(f"inverter_idle: {err}") from None
    if settings.threshold_w <= 0:
        raise ConfigError("inverter_idle.threshold_w: must be above 0 W")
    if settings.minutes < 1:
        raise ConfigError("inverter_idle.minutes: at least 1 minute")
    if settings.hold_minutes < 0:
        raise ConfigError("inverter_idle.hold_minutes: can't be negative")
    if (settings.quiet_start is None) != (settings.quiet_end is None):
        raise ConfigError("inverter_idle: set both quiet_start and quiet_end, or neither")
    return settings


def _parse_heater(raw: dict, bank: BankConfig) -> heater_mod.Settings:
    h = raw.get("heater") or {}
    try:
        settings = heater_mod.Settings(
            on_delta_w=float(h.get("on_delta_w", heater_mod.ON_DELTA_W)),
            off_delta_w=float(h.get("off_delta_w", heater_mod.OFF_DELTA_W)),
            baseline_max_w=float(h.get("baseline_max_w", heater_mod.BASELINE_MAX_W)),
            default_baseline_w=float(h.get("default_baseline_w",
                                           heater_mod.DEFAULT_BASELINE_W)),
            pack_count=bank.pack_count,
        )
    except (TypeError, ValueError) as err:
        raise ConfigError(f"heater: {err}") from None
    # Off below on, or a run would end on the sample that started it.
    if not 0 < settings.off_delta_w < settings.on_delta_w:
        raise ConfigError("heater: need 0 < off_delta_w < on_delta_w")
    return settings


@dataclass(frozen=True)
class UiConfig:
    """What the UI process needs (cerberus.ui): where to listen, the database,
    and the few analysis values its views use."""
    host: str = "0.0.0.0"
    port: int = 8088
    sqlite_path: str = ""
    pack_count: int = 1
    capacity_ah: float | None = None
    timezone: str | None = None
    path_limit_mohm: float = 75.0
    full_remind_days: float = 30.0
    def_low_pct: float = 20.0
    service_due_mi: float = 500.0
    temperature_unit: str = "F"
    # Net charge current that means another charger is on (bank.charge_on_a):
    # the UI's "is the van moving" test for phone positions (cerberus.phonefix).
    charge_on_a: float = 20.0
    # The VIN the Chassis tab's recalls card is for; None with no VIN or vehicle.recalls off.
    vin: str | None = None
    # Where the UI's footer points for its source code (AGPL-3.0 section 13).
    source_url: str = "https://github.com/kishg/Cerberus-Core"


# Settings changed in the UI land here, beside config.yaml, and win over it.
# config.yaml stays hand-edited: rewriting it through a YAML library would
# drop every comment in it. See cerberus.settings.
SETUP_FILE = "setup.yaml"


def setup_path(config_path: str | Path) -> Path:
    return Path(config_path).with_name(SETUP_FILE)


# Top-level mappings setup.yaml replaces whole rather than merging into: a
# detected pack map must not keep a pack config.yaml lists but the van no
# longer has.
# Dotted paths. Likewise a scanned set of Bluetooth devices replaces the
# configured one.
REPLACED_KEYS = ("packs", "ble.pack_addresses", "ble.cabin_sensors")


def merge(base: dict, over: dict, _path: str = "") -> dict:
    """Deep merge: mappings merge key by key, anything else in `over` wins
    (and so do the REPLACED_KEYS mappings, whole)."""
    out = dict(base)
    for k, v in (over or {}).items():
        path = f"{_path}{k}"
        if (isinstance(v, dict) and isinstance(out.get(k), dict)
                and path not in REPLACED_KEYS):
            out[k] = merge(out[k], v, _path=path + ".")
        else:
            out[k] = v
    return out


def read_raw(path: str | Path) -> dict:
    """config.yaml with setup.yaml merged over it. A box not set up yet has
    no config.yaml; that reads as empty (see is_set_up)."""
    try:
        raw = yaml.safe_load(Path(path).read_text()) or {}
    except FileNotFoundError:
        raw = {}
    sp = setup_path(path)
    if sp.exists():
        over = yaml.safe_load(sp.read_text()) or {}
        if not isinstance(over, dict):
            raise ConfigError(f"{sp}: must be a mapping")
        raw = merge(raw, over)
    return raw


def _parse_victron(raw: dict) -> VictronConfig:
    """victron: record_settings (default on) and expect {path: value}."""
    v = raw.get("victron") or {}
    if not isinstance(v, dict):
        raise ConfigError("victron must be a mapping")
    expect = v.get("expect") or {}
    if not isinstance(expect, dict):
        raise ConfigError("victron.expect must map setting paths to values")
    for path, want in expect.items():
        if not isinstance(want, (int, float, str)) or isinstance(want, bool):
            raise ConfigError(f"victron.expect.{path}: a number or a string")
    return VictronConfig(
        record_settings=_parse_bool(v.get("record_settings", True), "victron.record_settings"),
        expect={str(k).strip().strip("/"): w for k, w in expect.items()},
    )


def _acr_expect(raw) -> dict:
    """ble.acr_expect: {"$LIST name": number}. Names are matched exactly."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("ble.acr_expect must map $LIST names to numbers")
    try:
        return {str(k).strip(): int(v) for k, v in raw.items()}
    except (TypeError, ValueError):
        raise ConfigError("ble.acr_expect values must be whole numbers in the ACR's "
                          "units, e.g. 1420 for 14.20 V") from None


def load_ui(path: str | Path) -> UiConfig:
    """Like load_analysis, needs no MQTT password: the UI never talks to MQTT."""
    raw = read_raw(path)
    u = raw.get("ui") or {}
    bank = _parse_bank(raw)
    prof = _parse_system(raw)
    drives = _parse_drives(raw, prof, bank)
    solar_path = _parse_solar_path(raw, prof, bank)
    try:
        port = int(u.get("port", 8088))
    except (TypeError, ValueError):
        raise ConfigError(f"ui.port: {u.get('port')!r} is not an integer") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"ui.port must be 1-65535 (got {port})")
    return UiConfig(
        # 0.0.0.0: reachable from a phone on the van LAN, and over Tailscale.
        host=str(u.get("host", "0.0.0.0")),
        port=port,
        sqlite_path=str((raw.get("storage") or {}).get("sqlite_path", "")),
        pack_count=bank.pack_count,
        capacity_ah=bank.capacity_ah,
        timezone=_parse_timezone(raw),
        path_limit_mohm=solar_path.path_limit_mohm,
        full_remind_days=float((raw.get("full_charge") or {}).get("remind_after_days", 30)),
        def_low_pct=_parse_def_low_pct(raw),
        service_due_mi=_parse_service_due_mi(raw),
        temperature_unit=_parse_temperature_unit(raw),
        source_url=str(u.get("source_url", UiConfig.source_url)),
        charge_on_a=bank.charge_on_a,
        vin=(lambda v: v.vin if v.recalls else None)(_parse_vehicle(raw)),
    )


def load_analysis(path: str | Path) -> tuple[DrivesConfig, solar_path_mod.Settings, str | None]:
    """The drive and solar-path settings and the configured time zone alone,
    for tools that rebuild reports offline. Unlike load(), needs no MQTT
    password."""
    raw = read_raw(path)
    prof = _parse_system(raw)
    bank = _parse_bank(raw)
    drives = _parse_drives(raw, prof, bank)
    return drives, _parse_solar_path(raw, prof, bank), _parse_timezone(raw)


NOT_SET_UP = "not set up yet: no Cerbo connection (mqtt.portal_id); run setup in the UI"


def is_set_up(path: str | Path) -> bool:
    """Whether this box knows its Cerbo (first-run setup has happened)."""
    try:
        raw = read_raw(path)
    except (ConfigError, yaml.YAMLError):
        return True          # a config exists, it just doesn't load: not a first run
    return bool((raw.get("mqtt") or {}).get("portal_id"))


def load(path: str | Path) -> Config:
    from .secretstore import SecretStore
    return from_raw(read_raw(path), password=envfile_mod.mqtt_password(path),
                    store=SecretStore.for_config(path))


def _token(env_var: str, store, own_name: str, fallback: str) -> str:
    """A Cloud token: the environment, then the secrets store (its own name, then the shared
    cloud_token), then config.yaml (cerberus.secretstore)."""
    from .secretstore import CLOUD_TOKEN, lookup
    return lookup(env_var, store, (own_name, CLOUD_TOKEN), fallback)


def from_raw(raw: dict, password: str | None = None, store=None) -> Config:
    """Build and validate a Config from merged YAML. The password comes from
    the environment unless given (validation passes a placeholder)."""
    if not (raw.get("mqtt") or {}).get("portal_id"):
        raise ConfigError(NOT_SET_UP)
    password = password or os.environ.get("CERBERUS_MQTT_PASSWORD", "")
    if not password:
        raise ConfigError(
            "CERBERUS_MQTT_PASSWORD env var is required (Cerbo Remote Console password)."
        )

    m = raw["mqtt"]
    # Failover list. Env override wins (CSV); else yaml mqtt.hosts list; else
    # the legacy single mqtt.host string. Hosts are stable identifiers
    # (hostnames, not IPs) so DHCP-renewal doesn't break the binding.
    env_host = os.environ.get("CERBERUS_MQTT_HOST")
    if env_host:
        hosts_raw = [h.strip() for h in env_host.split(",") if h.strip()]
    elif m.get("hosts"):
        hosts_raw = [str(h).strip() for h in m["hosts"] if str(h).strip()]
    elif m.get("host"):
        hosts_raw = [str(m["host"]).strip()]
    else:
        hosts_raw = []
    if not hosts_raw:
        raise ConfigError(
            "MQTT host not set — provide mqtt.host or mqtt.hosts in config.yaml, "
            "or CERBERUS_MQTT_HOST env (comma-separated for multi-host)."
        )
    hosts = tuple(hosts_raw)
    mqtt = MqttConfig(
        host=hosts[0],
        hosts=hosts,
        port=int(m.get("port", 1883)),
        portal_id=m["portal_id"],
        username=m.get("username", m["portal_id"]),
        password=password,
        keepalive_publish_seconds=int(m.get("keepalive_publish_seconds", 30)),
        primary_topic=m.get("primary_topic", "system/0/Batteries"),
        publish_namespace=m.get("publish_namespace", "cerberus"),
        ha_discovery_prefix=m.get("ha_discovery_prefix", "homeassistant"),
        full_republish_seconds=int(m.get("full_republish_seconds", 300)),
        cloud_fallback=bool(m.get("cloud_fallback", False)),
        cloud_after_seconds=int(m.get("cloud_after_seconds", 180)),
    )
    s = raw.get("storage") or {}
    if not (os.environ.get("CERBERUS_SQLITE_PATH") or s.get("sqlite_path")):
        raise ConfigError("storage.sqlite_path is not set")
    storage = StorageConfig(
        sqlite_path=os.environ.get("CERBERUS_SQLITE_PATH") or str(s["sqlite_path"]),
        sample_downsample_seconds=int(s.get("sample_downsample_seconds", 30)),
    )
    sync_raw = raw.get("sync") or {}
    sync = SyncConfig(
        enabled=bool(sync_raw.get("enabled", False)),
        target_url=sync_raw.get("target_url", ""),
        auth_token=_token("CERBERUS_SYNC_TOKEN", store, "sync_token", sync_raw.get("auth_token", "")),
        batch_size=int(sync_raw.get("batch_size", 500)),
        interval_seconds=int(sync_raw.get("interval_seconds", 60)),
        request_timeout_seconds=int(sync_raw.get("request_timeout_seconds", 10)),
        tables=_parse_sync_tables(sync_raw.get("tables")),
        share_position=_parse_bool(sync_raw.get("share_position", False), "sync.share_position"),
        prompt_seconds=int(sync_raw.get("prompt_seconds", 30)),
        metered=_parse_bool(sync_raw.get("metered", False), "sync.metered"),
    )
    if sync.enabled and not sync.target_url:
        raise ConfigError("sync.enabled is true but sync.target_url is empty.")
    if sync.prompt_seconds < 5 or sync.interval_seconds < 5:
        raise ConfigError("sync.prompt_seconds and sync.interval_seconds must be at least 5.")

    bank = _parse_bank(raw)
    packs = _parse_packs(raw)
    if not packs and bank.source == model_mod.SOURCE_PACKS:
        raise ConfigError(
            "packs map is empty — set uc<NNN> -> pack_id in config.yaml, or "
            "bank.source: monitor for a bank measured by one battery monitor"
        )

    ble_raw = raw.get("ble") or {}
    ble_addrs_raw = ble_raw.get("pack_addresses") or {}
    ble_addrs: dict[int, str] = {}
    for k, v in ble_addrs_raw.items():
        try:
            ble_addrs[int(k)] = str(v)
        except (TypeError, ValueError):
            raise ConfigError(f"ble.pack_addresses: bad pack id {k!r}")
    w_raw = raw.get("weather") or {}
    weather = WeatherConfig(
        # On by default: it costs one request per 15 min, and a new van has
        # nothing else telling it the outside temperature. It waits for a
        # position (GPS, phone, ZIP or latitude/longitude) before fetching.
        enabled=bool(w_raw.get("enabled", True)),
        latitude=float(w_raw.get("latitude", 0.0)),
        longitude=float(w_raw.get("longitude", 0.0)),
        # met.no rejects requests without an identifying User-Agent and asks
        # for contact information. Until 5.6 this was required with no
        # default, so one install's misuse couldn't get a shared one blocked;
        # a new van now gets DEFAULT_WEATHER_UA (the project's site as the
        # contact) so weather works out of the box. Fine for a handful of
        # beta vans; a fleet should give each install its own.
user_agent=str(w_raw.get("user_agent", DEFAULT_WEATHER_UA)).strip(),
        interval_seconds=int(w_raw.get("interval_seconds", 900)),
        request_timeout_seconds=int(w_raw.get("request_timeout_seconds", 10)),
        zip_code=_parse_zip(w_raw.get("zip_code")),
    )
    if weather.enabled:
        if not weather.user_agent:
            raise ConfigError(
                "weather.enabled is true but weather.user_agent is empty — "
                "met.no requires an identifying User-Agent with contact info."
            )
        if not (-90 <= weather.latitude <= 90) or not (-180 <= weather.longitude <= 180):
            raise ConfigError(
                f"weather lat/lon out of range: {weather.latitude}, {weather.longitude}"
            )

    cabin_raw = ble_raw.get("cabin_sensors") or {}
    if not isinstance(cabin_raw, dict) or any(not str(v).strip() for v in cabin_raw.values()):
        raise ConfigError("ble.cabin_sensors: every sensor needs a name (cabin, fridge, ...)")
    ble = BleConfig(
        cabin_sensors={str(k): str(v) for k, v in cabin_raw.items()},
        cabin_sample_seconds=int(ble_raw.get("cabin_sample_seconds", 60)),
        enabled=bool(ble_raw.get("enabled", False)),
        pack_addresses=ble_addrs,
        sample_downsample_seconds=int(
            ble_raw.get("sample_downsample_seconds",
                        storage.sample_downsample_seconds)
        ),
        reconnect_backoff_seconds=int(ble_raw.get("reconnect_backoff_seconds", 5)),
        connect_timeout_seconds=float(ble_raw.get("connect_timeout_seconds", 60.0)),
        acr_address=str(ble_raw.get("acr_address") or "").strip(),
        acr_sample_seconds=int(ble_raw.get("acr_sample_seconds", 30)),
        acr_settings_seconds=int(ble_raw.get("acr_settings_seconds", 86400)),
        acr_expect=_acr_expect(ble_raw.get("acr_expect")),
    )
    # At least one device: packs, the ACR, or a temperature sensor alone (a
    # van whose batteries aren't Lithionics can still log its cabin).
    if ble.enabled and not (ble.pack_addresses or ble.acr_address or ble.cabin_sensors):
        raise ConfigError("ble.enabled is true but no Bluetooth device is set; "
                          "use Settings > Find Bluetooth devices")

    obd_raw = raw.get("obd") or {}
    obd = ObdConfig(
        enabled=bool(obd_raw.get("enabled", False)),
        address=str(obd_raw.get("address", "")).strip(),
        # Defaulted to the Nordic UART Service, which is the common BLE-serial
        # profile — but only a guess for any given adapter, so it is
        # overridable. The packs on this rig use FFE0/FFE1 instead.
        write_char=str(obd_raw.get("write_char", obd_mod.DEFAULT_WRITE_CHAR)).strip(),
        notify_char=str(obd_raw.get("notify_char", obd_mod.DEFAULT_NOTIFY_CHAR)).strip(),
        # 2 s is deliberate. RPM is the signal and it moves fast; sampling it
        # slower than the 30 s electrical cadence would defeat the purpose of
        # correlating the two.
        poll_seconds=int(obd_raw.get("poll_seconds", 2)),
        command_timeout_seconds=float(obd_raw.get("command_timeout_seconds", 1.0)),
        init_timeout_seconds=float(obd_raw.get("init_timeout_seconds", 10.0)),
        connect_timeout_seconds=float(obd_raw.get("connect_timeout_seconds", 60.0)),
        reconnect_backoff_seconds=int(obd_raw.get("reconnect_backoff_seconds", 5)),
        parked_after_empty_polls=int(obd_raw.get("parked_after_empty_polls", 3)),
        parked_probe_seconds=int(obd_raw.get("parked_probe_seconds", 300)),
        running_volts=float(obd_raw.get("running_volts", 13.3)),
        extra=_load_obd_extra(obd_raw.get("extra") or []),
    )
    if obd.enabled:
        if not obd.address:
            raise ConfigError(
                "obd.enabled is true but obd.address is empty — set the adapter's "
                "CoreBluetooth UUID (macOS) or MAC, found with "
                "`python tools/ble_capture.py scan`."
            )
        if obd.poll_seconds < 1:
            raise ConfigError(f"obd.poll_seconds must be >= 1 (got {obd.poll_seconds})")
        if obd.parked_after_empty_polls < 1:
            raise ConfigError(
                f"obd.parked_after_empty_polls must be >= 1 (got {obd.parked_after_empty_polls})"
            )
        if obd.parked_probe_seconds < 30:
            raise ConfigError(
                f"obd.parked_probe_seconds must be >= 30 (got {obd.parked_probe_seconds}) — "
                "anything shorter keeps the adapter awake on the chassis battery"
            )
        # The reader runs inside the BLE sidecar, sharing its event loop and
        # CoreBluetooth connection slots. With ble disabled that process does
        # not start at all, so the adapter would never be polled and the
        # failure would be silent.
        if not ble.enabled:
            raise ConfigError(
                "obd.enabled is true but ble.enabled is false — the OBD reader "
                "runs inside the BLE sidecar, which will not start."
            )

    g_raw = raw.get("govee_cloud") or {}
    govee_cloud = GoveeCloudConfig(
        enabled=bool(g_raw.get("enabled", False)),
        sensor=str(g_raw.get("sensor", "cabin")),
        sku=str(g_raw.get("sku", "")).strip(),
        device=str(g_raw.get("device", "")).strip(),
        interval_seconds=int(g_raw.get("interval_seconds", 300)),
        request_timeout_seconds=int(g_raw.get("request_timeout_seconds", 10)),
    )
    if govee_cloud.enabled and not (govee_cloud.sku and govee_cloud.device):
        raise ConfigError("govee_cloud.enabled is true but sku/device are unset.")
    # The API key is NOT checked here: it lives in .env, and a missing key
    # should cost the cabin fallback, not stop the collector from starting.

    system = _parse_system(raw)
    drives = _parse_drives(raw, system, bank)
    # Bank voltages the config leaves unset come from the profile, so a 24 V
    # bank does not inherit 12 V alarm levels.
    thresholds = dict(raw.get("thresholds") or {})
    thresholds.setdefault("low_voltage_crit_v", system.crit_v)
    # Likewise the solar-open thresholds come from the array, and its
    # "another charger is on" guard is the same one the drive report uses.
    solar = _parse_solar_array(raw)
    for key, value in detectors_mod.solar_open_thresholds(
            solar.array_voc_v, solar.array_w).items():
        thresholds.setdefault(key, value)
    thresholds.setdefault("solar_open_charging_guard_a", bank.charge_on_a)
    thresholds["def_low_pct"] = _parse_def_low_pct(raw)
    thresholds["service_due_mi"] = _parse_service_due_mi(raw)
    full_charge = dict(raw.get("full_charge") or {})
    full_charge.setdefault("absorption_voltage_min", system.full_min_v)

    return Config(
        mqtt=mqtt,
        storage=storage,
        sync=sync,
        packs=packs,
        thresholds=thresholds,
        full_charge=full_charge,
        ble=ble,
        weather=weather,
        obd=obd,
        govee_cloud=govee_cloud,
        drives=drives,
        ha_mqtt=HaMqttConfig(
            enabled=_parse_bool((raw.get("ha_mqtt") or {}).get("enabled", False), "ha_mqtt.enabled"),
            host=str((raw.get("ha_mqtt") or {}).get("host", "127.0.0.1")),
            port=int((raw.get("ha_mqtt") or {}).get("port", 1883)),
            import_topics=tuple(str(t).strip() for t in
                                ((raw.get("ha_mqtt") or {}).get("import_topics") or [])
                                if str(t).strip()),
        ),
        solar_path=_parse_solar_path(raw, system, bank),
        heater=_parse_heater(raw, bank),
        fast_capture=_parse_fast_capture(raw, _parse_heater(raw, bank)),
        bank=bank,
        system=system,
        solar=solar,
        timezone=_parse_timezone(raw),
        temperature_unit=_parse_temperature_unit(raw),
        victron=_parse_victron(raw),
        inverter_idle=_parse_inverter_idle(raw),
        wifi_ap=_parse_wifi_ap(raw),
        gx_port=_parse_gx_port(raw),
        health_report=_parse_health_report(raw, store),
        support=_parse_support(raw),
        vehicle=_parse_vehicle(raw),
    )
