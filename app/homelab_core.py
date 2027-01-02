"""Data-fetching and control helpers for the HOMELAB//CTRL web dashboard."""
from __future__ import annotations
import os, re, socket, threading, time, json
import math
import logging
import tempfile
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import psutil, requests
from dotenv import load_dotenv
import yaml

# Source opt-ins are initialized when benchmarks is imported, so local .env
# settings must be available first (Compose already supplies process env).
load_dotenv()

import benchmarks
import health_report
import security_report

_log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
LIFECYCLE_URL = os.getenv("LIFECYCLE_URL", "").strip()
LIFECYCLE_API_KEY = os.getenv("LIFECYCLE_API_KEY", "")
LIFECYCLE_CA_FILE = os.getenv("LIFECYCLE_CA_FILE", "").strip()
ADGUARD_URL  = os.getenv("ADGUARD_URL")          # None if not set → feature disabled
ADGUARD_USER = os.getenv("ADGUARD_USER", "")
ADGUARD_PASS = os.getenv("ADGUARD_PASS", "")
NFS_MOUNTS    = [m.strip() for m in os.getenv("NFS_MOUNTS", "/mnt/nas").split(",") if m.strip()]
SHELLY_PLUG_URL   = os.getenv("SHELLY_PLUG_URL")    # None if not set → feature disabled
SHELLY_PLUG_2_URL = os.getenv("SHELLY_PLUG_2_URL")  # None if not set → feature disabled
OLLAMA_URL = os.getenv("OLLAMA_URL")               # None if not set → feature disabled
LLAMA_SERVER_URL = os.getenv("LLAMA_SERVER_URL")          # None if not set → feature disabled
LLAMA_BOLT_URL = os.getenv("LLAMA_BOLT_URL")              # None if not set → feature disabled
LLAMA_COMPANION_URL = os.getenv("LLAMA_COMPANION_URL")    # None if not set → feature disabled
RADIANCE_GLIMMER_URL = os.getenv("RADIANCE_GLIMMER_URL")  # None if not set → feature disabled
RADIANCE_QWEN4_URL = os.getenv("RADIANCE_QWEN4_URL")      # None if not set → feature disabled
STRATA_NANO_URL = os.getenv("STRATA_NANO_URL")            # None if not set → feature disabled
PYROCLAST_NANO_URL = os.getenv("PYROCLAST_NANO_URL")      # None if not set → feature disabled
PYROCLAST_QWEN4_URL = os.getenv("PYROCLAST_QWEN4_URL")
STREAM_SPOOL_DIR = os.getenv("STREAM_SPOOL_DIR")  # None if not set → feature disabled
SECURITY_REPORT_DIR = os.getenv("SECURITY_REPORT_DIR")  # None if not set → feature disabled
HEALTH_REPORT_DIR = os.getenv("HEALTH_REPORT_DIR")  # None if not set → feature disabled
# ── OpenCode Go usage (opencode go card) ─────────────────────────────────────
OPENCODE_GO_ENABLED = os.getenv("OPENCODE_GO_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
# The key normally comes from OPENCODE_GO_API_KEY.  For local development the
# fallback reads opencode's own auth store (the same token the CLI uses) —
# the server container should get the env var instead (see .env.example).
OPENCODE_GO_API_KEY  = os.getenv("OPENCODE_GO_API_KEY")  # None → read auth store
OPENCODE_AUTH_FILE   = os.getenv(
    "OPENCODE_AUTH_FILE", os.path.expanduser("~/.local/share/opencode/auth.json")
)
OPENCODE_USAGE_URL   = "https://opencode.ai/zen/go/v1/usage"
OPENCODE_GO_TTL      = 60  # seconds to cache a successful upstream response
# Go plan allowances/pricing table — from the authenticated Go models
# endpoint (the same feed the usage panel uses; no docs scraping).  On
# failure the parser degrades gracefully: last-known-good is served as
# "stale".
OPENCODE_LIMITS_URL  = "https://opencode.ai/inference/go/v1/models"
OPENCODE_LIMITS_TTL  = 3600  # seconds between models-endpoint refetches
OPENCODE_LIMITS_RETRY = 300  # seconds to back off after a failed refetch
LITELLM_CONFIG_FILE = os.getenv("LITELLM_CONFIG_FILE", "")
# ── Desktop control (Wake-on-LAN + remote power off) — see SETUP.md § 6 ──────
# Request files are action selectors only; the WoL magic packet itself is
# broadcast on the LAN by the host-side handler (host/desktop-power-handler.sh),
# which reads WOL_BROADCAST / WOL_PORT from the repo .env. The container only
# needs the MAC (feature flag + validation) and the IP (UP/OFF status probe).
_MAC_RE   = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
WOL_MAC_ERROR = ""
_WOL_RAW_MAC  = (os.getenv("WOL_DESKTOP_MAC") or "").strip().lower()
if _WOL_RAW_MAC and not _MAC_RE.match(_WOL_RAW_MAC):
    WOL_MAC_ERROR = f"WOL_DESKTOP_MAC is not a valid MAC: {_WOL_RAW_MAC!r}"
WOL_DESKTOP_MAC   = _WOL_RAW_MAC if _WOL_RAW_MAC and not WOL_MAC_ERROR else None
WOL_DESKTOP_IP    = os.getenv("WOL_DESKTOP_IP")           # None → status probe disabled
DESKTOP_SPOOL_DIR = os.getenv("DESKTOP_SPOOL_DIR")        # None → wake/poweroff disabled

def _portainer_request(method: str, path: str, timeout: float):
    parsed = urlsplit(LIFECYCLE_URL)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Lifecycle gateway requires an HTTPS origin")
    if not LIFECYCLE_API_KEY or not LIFECYCLE_CA_FILE:
        raise ValueError("Lifecycle gateway requires credentials and a trusted certificate")
    # Sessions are request-local: FastAPI handlers run in multiple threads.
    with requests.Session() as session:
        session.trust_env = False  # no proxy, netrc, or environment CA overrides
        return session.request(
            method, f"{LIFECYCLE_URL.rstrip('/')}{path}",
            headers={"X-API-Key": LIFECYCLE_API_KEY}, timeout=timeout,
            verify=LIFECYCLE_CA_FILE, allow_redirects=False,
        )


# ── Static system info (probed once at startup) ──────────────────────────────
# Many helpers only need *which* sensor / device / mount point to read, not the
# live value.  Doing that detection on every poll is wasted work — interfaces
# and hwmon paths are static for the lifetime of the process.  This dataclass
# caches all the cheap-to-compute, slow-to-change facts so the hot-path
# getters only read the live counter.

from dataclasses import dataclass, field

@dataclass
class _GpuPaths:
    """Cached sysfs paths for a single detected AMD GPU.

    ``None`` for any path that doesn't exist on the host (e.g. some cards
    don't expose fan1_input).
    """
    hwmon_path:    str | None
    card_path:     str | None
    temp_junction: str | None = None   # temp2_input (preferred)
    temp_edge:     str | None = None   # temp1_input (fallback)
    fan_rpm:       str | None = None   # fan1_input (sysfs path)
    fan_max:       int | None = None   # fan1_max value (resolved once, stored as int)
    fan_pwm:       str | None = None   # pwm1 (sysfs path)
    power:         str | None = None   # power1_average (µW)
    power_inst:    str | None = None   # power1_instantaneous (µW)
    usage:         str | None = None   # gpu_busy_percent
    vram_total:    str | None = None   # mem_info_vram_total (bytes)
    vram_used:     str | None = None   # mem_info_vram_used  (bytes)

    def live_paths(self) -> list[str]:
        """Sysfs files that the live getters will actually read."""
        return [p for p in (
            self.temp_junction, self.temp_edge, self.fan_rpm,
            self.fan_pwm, self.power, self.power_inst, self.usage,
            self.vram_total, self.vram_used,
        ) if p is not None]


@dataclass
class SystemInfo:
    """Process-wide cache of static OS / hardware facts.

    Populated lazily on first use of :func:`get_system_info` and held as a
    module-level singleton.  All values are safe to read concurrently.
    """
    boot_time: float = 0.0
    host_ipv4: str = "n/a"
    cpu_temp_sensor: tuple[str, int] | None = None   # (key, index in sensors[key])

    # /mnt/nas etc. — only those that actually exist as a directory
    nfs_mounts: list[str] = field(default_factory=list)

    # Pre-resolved AMD GPU sysfs paths (None if no AMD GPU is present)
    amd_gpu: _GpuPaths | None = None

    # ── probing ─────────────────────────────────────────────────────────────

    @classmethod
    def probe(cls) -> "SystemInfo":
        self = cls()
        self.boot_time       = psutil.boot_time()
        self.host_ipv4       = self._detect_ip()
        self.cpu_temp_sensor = self._detect_cpu_temp_sensor()
        self.nfs_mounts      = self._detect_nfs_mounts()
        self.amd_gpu         = self._detect_amd_gpu()
        return self

    @staticmethod
    def _detect_ip() -> str:
        # The web container runs on a docker bridge, so its own interfaces are
        # the container's (192.168.144.x), not the host's.  HOST_IP is set in
        # docker-compose.yml (host networking was dropped for security); only
        # fall back to interface probing when unset (dev outside compose).
        env_ip = os.environ.get("HOST_IP", "").strip()
        if env_ip:
            return env_ip
        for iface, addrs in psutil.net_if_addrs().items():
            if iface == "lo":
                continue
            for a in addrs:
                if a.family == 2 and not a.address.startswith("127."):
                    return a.address
        return "n/a"

    @staticmethod
    def _detect_cpu_temp_sensor() -> tuple[str, int] | None:
        """Pick the first available sensor in our preferred order."""
        try:
            sensors = psutil.sensors_temperatures()
        except Exception:
            return None
        for key in ("coretemp", "cpu_thermal", "k10temp", "acpitz"):
            arr = sensors.get(key)
            if arr:
                return key, 0
        return None

    @staticmethod
    def _detect_nfs_mounts() -> list[str]:
        out: list[str] = []
        for mp in NFS_MOUNTS:
            if os.path.isdir(mp):
                out.append(mp)
        return out

    @staticmethod
    def _detect_amd_gpu() -> "_GpuPaths | None":
        """Find amdgpu hwmon + the matching drm card; pre-resolve every path
        we will need so the live getter is just a series of ``open()`` calls.
        """
        import glob

        # 1) amdgpu hwmon
        hwmon_path: str | None = None
        for cand in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            try:
                if open(f"{cand}/name").read().strip() == "amdgpu":
                    hwmon_path = cand
                    break
            except Exception:
                continue
        if hwmon_path is None:
            return None

        # 2) drm card bound to the AMD driver (prefer non-boot display)
        card_path: str | None = None
        for card in sorted(glob.glob("/sys/class/drm/card[0-9]")):
            try:
                if open(f"{card}/device/vendor").read().strip() != "0x1002":
                    continue
                boot_vga = open(f"{card}/device/boot_vga").read().strip() == "1"
                if not boot_vga:
                    card_path = card
                    break
                if card_path is None:
                    card_path = card
            except Exception:
                continue

        def _exists(p: str) -> str | None:
            return p if os.path.exists(p) else None

        # Read fan1_max once — it's a static value, no need to re-read every poll.
        fan1_max_val: int | None = None
        for cand in (f"{hwmon_path}/fan1_max", f"{card_path}/device/hwmon/fan1_max"):
            try:
                fan1_max_val = int(open(cand).read().strip())
                break
            except Exception:
                continue

        paths = _GpuPaths(
            hwmon_path    = hwmon_path,
            card_path     = card_path,
            temp_junction = _exists(f"{hwmon_path}/temp2_input"),
            temp_edge     = _exists(f"{hwmon_path}/temp1_input"),
            fan_rpm       = _exists(f"{hwmon_path}/fan1_input"),
            fan_max       = fan1_max_val,
            fan_pwm       = _exists(f"{hwmon_path}/pwm1"),
            power         = _exists(f"{hwmon_path}/power1_average"),
            power_inst    = _exists(f"{hwmon_path}/power1_instantaneous"),
            usage         = _exists(f"{card_path}/device/gpu_busy_percent") if card_path else None,
            vram_total    = _exists(f"{card_path}/device/mem_info_vram_total") if card_path else None,
            vram_used     = _exists(f"{card_path}/device/mem_info_vram_used") if card_path else None,
        )
        if not paths.live_paths():
            return None
        return paths


# Singleton — populated on first call to get_system_info()
_system_info: SystemInfo | None = None
_system_info_lock = threading.Lock()

def get_system_info() -> SystemInfo:
    """Return the process-wide :class:`SystemInfo` singleton (probed once)."""
    global _system_info
    if _system_info is not None:
        return _system_info
    with _system_info_lock:
        if _system_info is None:
            _system_info = SystemInfo.probe()
    return _system_info

# ── Net speed ─────────────────────────────────────────────────────────────────
_prev_net   = None
_prev_net_t = None
_net_lock   = threading.Lock()

def net_speed() -> tuple[float, float]:
    """Return (tx_bytes/s, rx_bytes/s) since last call."""
    global _prev_net, _prev_net_t
    with _net_lock:
        n, now = psutil.net_io_counters(), time.monotonic()
        prev, prev_t = _prev_net, _prev_net_t   # snapshot: narrowed below
        if prev is None or prev_t is None:
            _prev_net, _prev_net_t = n, now
            return 0.0, 0.0
        dt = (now - prev_t) or 1e-3
        tx = (n.bytes_sent - prev.bytes_sent) / dt
        rx = (n.bytes_recv - prev.bytes_recv) / dt
        _prev_net, _prev_net_t = n, now
        return tx, rx

# ── Portainer endpoint discovery ──────────────────────────────────────────────
_eids:      list[int] | None = None
_env_names: dict[int, str]   = {}
_eid_lock   = threading.Lock()

def get_eids() -> list[int]:
    global _eids, _env_names
    with _eid_lock:
        if _eids is not None:
            return _eids
    try:
        r = _portainer_request("GET", "/api/endpoints", timeout=3)
        if r.ok and r.json():
            with _eid_lock:
                _eids      = [e["Id"]   for e in r.json()]
                _env_names = {e["Id"]: e["Name"] for e in r.json()}
            return _eids
    except Exception:
        pass
    return []

# ── Container listing ─────────────────────────────────────────────────────────

def _parse_container(c: dict, host: str, eid: int) -> dict:
    seen_ports: set[str] = set()
    ports: list[str] = []
    for p in c.get("Ports", []):
        pub  = p.get("PublicPort")
        priv = p.get("PrivatePort")
        proto = p.get("Type", "tcp")
        if pub:
            entry = f"{pub}\u2192{priv}/{proto}"
            if entry not in seen_ports:
                seen_ports.add(entry)
                ports.append(entry)
    return {
        "id":     c["Id"][:12],
        "name":   c["Names"][0].lstrip("/"),
        "state":  c["State"],
        "status": c["Status"],
        "image":  c["Image"].split("/")[-1].split(":")[0],
        "host":   host,
        "eid":    eid,
        "ports":  ports,
        "critical": bool(c.get("LifecycleCritical", False)),
    }

def portainer_containers() -> tuple[list[dict], bool]:
    """Fetch all containers from all discovered Portainer endpoints.

    Returns (containers, ok); ok is False when no endpoint answered — an
    unreachable integration, not an empty host.
    """
    eids = get_eids()
    out: list[dict] = []
    failures = 0
    for eid in eids:
        try:
            r = _portainer_request(
                "GET", f"/api/endpoints/{eid}/docker/containers/json?all=true", timeout=4,
            )
            if r.ok:
                host = _env_names.get(eid, str(eid))
                out.extend(_parse_container(c, host, eid) for c in r.json())
            else:
                failures += 1
        except Exception:
            failures += 1
    return out, failures < len(eids)

def get_containers() -> tuple[list[dict], str]:
    """Return (containers, source): 'portainer' (data), 'none' (not
    configured / empty), or 'error' (configured but unreachable)."""
    containers, ok = portainer_containers()
    if LIFECYCLE_URL and not ok:
        return containers, "error"
    if containers:
        return containers, "portainer"
    return [], "none"

# ── Container actions ─────────────────────────────────────────────────────────

def container_action(cid: str, action: str, eid: int | None = None) -> tuple[bool, str]:
    """Start, stop, or restart a container via Portainer."""
    if action not in ("start", "stop", "restart") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", cid):
        return False, "invalid container action"
    if eid is None:
        eids = get_eids()
        eid  = eids[0] if eids else None
    if eid is None:
        return False, "no portainer endpoint"
    try:
        r = _portainer_request(
            "POST", f"/api/endpoints/{eid}/docker/containers/{cid}/{action}", timeout=15,
        )
        if r.status_code in (200, 204, 304):
            return True, f"{action} OK"
        return False, f"HTTP {r.status_code}"
    except Exception as exc:
        _log.warning("Portainer action failed (%s)", type(exc).__name__)
        return False, "Portainer request failed"

# ── System stats ──────────────────────────────────────────────────────────────

def get_temp() -> float | None:
    """Return CPU temperature in °C, or None if unavailable."""
    sensor = get_system_info().cpu_temp_sensor
    if sensor is None:
        return None
    key, idx = sensor
    try:
        return psutil.sensors_temperatures()[key][idx].current
    except Exception:
        return None

def get_system_stats() -> dict:
    """Return a dict of current CPU, RAM, swap, load, net, temp, uptime, and IP."""
    info = get_system_info()
    cpu = psutil.cpu_percent()
    mem = psutil.virtual_memory()
    swp = psutil.swap_memory()
    l1, l5, l15 = psutil.getloadavg()
    temp = get_temp()
    td   = timedelta(seconds=int(time.time() - info.boot_time))
    h, rem = divmod(td.seconds, 3600)
    m = rem // 60
    return {
        "cpu":          cpu,
        "cores":        psutil.cpu_count() or 1,
        "ram_pct":      mem.percent,
        "ram_used_gb":  round(mem.used  / 1024**3, 1),
        "ram_total_gb": round(mem.total / 1024**3, 1),
        "swap_pct":     swp.percent,
        "temp":         round(temp, 1) if temp is not None else None,
        "load1":        round(l1,  2),
        "load5":        round(l5,  2),
        "load15":       round(l15, 2),
        "uptime":       f"{td.days}d {h:02d}h {m:02d}m",
        "hostname":     os.environ.get("HOST_NAME", "").strip() or socket.gethostname(),
        "ip":           info.host_ipv4,
    }

# ── Storage ───────────────────────────────────────────────────────────────────

_SKIP_FS = ("tmpfs", "devtmpfs", "squashfs", "overlay", "efi")

def get_storage() -> list[dict]:
    """Return disk usage for NFS mounts and local partitions."""
    out, seen = [], set()
    mounts = get_system_info().nfs_mounts
    for mp in mounts:
        if not os.path.ismount(mp):
            out.append({"mount": mp, "error": "not mounted", "type": "NFS"})
            seen.add(mp)
            continue
        try:
            u = psutil.disk_usage(mp)
            out.append({"mount": mp, "used_gb": round(u.used/1024**3, 1),
                        "total_gb": round(u.total/1024**3, 1),
                        "percent": u.percent, "type": "NFS"})
            seen.add(mp)
        except Exception:
            out.append({"mount": mp, "error": "read error", "type": "NFS"})
    cnt = 0
    for p in psutil.disk_partitions(all=False):
        if p.mountpoint in seen or cnt >= 4:
            continue
        if any(x in p.fstype for x in _SKIP_FS):
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
            if u.total < 1e8:
                continue
            out.append({"mount": p.mountpoint, "used_gb": round(u.used/1024**3, 1),
                        "total_gb": round(u.total/1024**3, 1),
                        "percent": u.percent, "type": p.fstype})
            seen.add(p.mountpoint)
            cnt += 1
        except Exception:
            continue
    return out

# ── AdGuard ───────────────────────────────────────────────────────────────────

def get_adguard_stats() -> dict:
    """Return AdGuard Home query stats, or {'error': ...} on failure."""
    if not ADGUARD_URL:
        return {"error": "not configured"}
    try:
        r = requests.get(
            f"{ADGUARD_URL}/control/stats",
            auth=(ADGUARD_USER, ADGUARD_PASS), timeout=3,
        )
        if r.ok:
            d       = r.json()
            total   = d.get("num_dns_queries", 0)
            blocked = d.get("num_blocked_filtering", 0)
            return {
                "avg_ms":      round(d.get("avg_processing_time", 0) * 1000, 1),
                "queries":     total,
                "blocked":     blocked,
                "blocked_pct": round(blocked / total * 100 if total else 0, 1),
            }
    except Exception:
        pass
    return {"error": "unavailable"}


# ── OpenCode Go usage ─────────────────────────────────────────────────────────
# GET /zen/go/v1/usage (Bearer) returns the Go plan's rolling 5h / weekly /
# monthly windows: {status: ok|rate-limited, percent: 0-100 used, resetsAt}.
# The endpoint is request-driven (no background polling): the browser only
# calls it while the dashboard is open and visible, and a short TTL cache
# coalesces concurrent callers into at most one upstream call per minute.

_opencode_lock = threading.Lock()
_opencode_fetch_lock = threading.Lock()
_opencode_cache: dict = {"ts": 0.0, "data": None}


def _read_opencode_go_key() -> str | None:
    """Resolve the OpenCode Go API key: OPENCODE_GO_API_KEY if set, else the
    'opencode-go' entry in opencode's auth store. None if disabled or neither exists."""
    if not OPENCODE_GO_ENABLED:
        return None
    env_key = (OPENCODE_GO_API_KEY or "").strip()
    if env_key:
        return env_key
    try:
        with open(OPENCODE_AUTH_FILE) as fh:
            data = json.load(fh)
        entry = data.get("opencode-go") if isinstance(data, dict) else None
        key = entry.get("key") if isinstance(entry, dict) else None
        return key.strip() if isinstance(key, str) and key.strip() else None
    except (OSError, ValueError):
        return None


def get_opencode_go_usage() -> dict:
    with _opencode_fetch_lock:
        return _get_opencode_go_usage()


def _get_opencode_go_usage() -> dict:
    """Return the Go plan usage windows, or {'error': ...} on failure.

    Errors are mapped for the UI: 'auth' (bad key / no Go plan — upstream
    surfaces both as 401/403), 'unavailable' (network / unexpected shape).
    Successful responses are cached for OPENCODE_GO_TTL seconds in memory.
    """
    key = _read_opencode_go_key()
    if not key:
        return {"error": "not configured"}

    now = time.time()
    with _opencode_lock:
        cached = _opencode_cache["data"]
        if cached is not None and now - _opencode_cache["ts"] < OPENCODE_GO_TTL:
            return dict(cached)

    try:
        r = requests.get(
            OPENCODE_USAGE_URL,
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            timeout=5,
            # Never let a redirect forward the Bearer token to another host.
            allow_redirects=False,
        )
        if r.status_code in (401, 403):
            return {"error": "auth"}
        if r.status_code != 200:
            return {"error": "unavailable"}
        usage = r.json().get("usage") or {}
    except Exception:
        return {"error": "unavailable"}

    out: dict = {}
    for name in ("rolling", "weekly", "monthly"):
        w = usage.get(name)
        if not isinstance(w, dict):
            continue
        try:
            pct = max(0.0, min(100.0, float(w.get("percent"))))
        except (TypeError, ValueError):
            continue
        out[name] = {
            "percent":   pct,
            "resets_at": w.get("resetsAt"),
            "status":    w.get("status") or "ok",
        }
    if not out:
        return {"error": "unavailable"}

    with _opencode_lock:
        _opencode_cache["ts"]   = now
        _opencode_cache["data"] = out
    return dict(out)


_opencode_limits_lock = threading.Lock()
_opencode_limits_fetch_lock = threading.Lock()
_opencode_limits_cache: dict = {"ts": 0.0, "data": None, "fail_ts": 0.0}


def _go_price(value: object) -> float | None:
    """A finite, non-negative per-million list price; booleans are not numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def _go_limits_from_models_payload(payload: object) -> list[dict]:
    """One row per paid Go model from the models endpoint:
    {"name", "input_price", "output_price", "monthly"}.

    Monthly dollars come from each model's ``go.monthly_usage.go`` entry;
    the prices are the model's base ``cost.text`` list prices in USD per
    1M tokens.  Long-context price overrides and time-of-day multipliers
    are deliberately not applied: the panel shows the base list price.
    Free models and entries without a positive finite Go allowance are skipped; a
    paid model without a usable cost block keeps its row with null prices,
    and a paid entry without a non-empty string id is skipped rather than
    poisoning the name sort.
    """
    if not isinstance(payload, dict):
        return []
    out: list[dict] = []
    for m in payload.get("data") or []:
        if not isinstance(m, dict):
            continue
        name = m.get("id")
        if not isinstance(name, str) or not name:
            continue
        usage = (m.get("go") or {}).get("monthly_usage") or {}
        monthly = usage.get("go")
        if not isinstance(monthly, (int, float)) or isinstance(monthly, bool) \
                or not math.isfinite(monthly) or monthly <= 0:
            continue
        text = (m.get("cost") or {}).get("text") or {}
        out.append({
            "name":         name,
            "input_price":  _go_price((text.get("input") or {}).get("price")),
            "output_price": _go_price((text.get("output") or {}).get("price")),
            "monthly":      int(round(monthly)),
        })
    out.sort(key=lambda r: r["name"])
    return out


def get_opencode_go_limits() -> dict:
    with _opencode_limits_fetch_lock:
        return _get_opencode_go_limits()


def _get_opencode_go_limits() -> dict:
    """Go plan per-model allowances and base prices (monthly $ allowance plus
    $/1M-token input and output list prices), from the authenticated Go
    models endpoint.  Cached for
    OPENCODE_LIMITS_TTL; on failure the last-known-good copy is served with
    "stale": true (cold start with no source → error)."""
    key = _read_opencode_go_key()
    if not key:
        return {"error": "not configured"}

    now = time.time()
    with _opencode_limits_lock:
        cached = _opencode_limits_cache["data"]
        if cached is not None and now - _opencode_limits_cache["ts"] < OPENCODE_LIMITS_TTL:
            return dict(cached)
        if now - _opencode_limits_cache["fail_ts"] < OPENCODE_LIMITS_RETRY:
            # the last refetch failed — back off instead of retrying every request
            if cached is not None:
                return {**cached, "stale": True}
            return {"error": "unavailable"}

    models: list[dict] = []
    try:
        r = requests.get(
            OPENCODE_LIMITS_URL,
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                "User-Agent": "homelab-ctrl/2 (dashboard usage panel)",
            },
            timeout=10,
            # Never let a redirect forward the Bearer token to another host.
            allow_redirects=False,
        )
        if r.status_code == 200:
            models = _go_limits_from_models_payload(r.json())
    except Exception:
        pass

    with _opencode_limits_lock:
        _opencode_limits_cache["fail_ts"] = 0.0 if models else now
        if models:
            _opencode_limits_cache["ts"]   = now
            _opencode_limits_cache["data"] = {"models": models}
    if models:
        return {"models": models}
    if cached is not None:
        return {**cached, "stale": True}
    return {"error": "unavailable"}


# ── AI services: LiteLLM inventory + independent benchmark sources ─────────
# Inventory is local-only and deliberately narrow: public route alias, the
# upstream model ID, and model_info.mode.  No provider credentials or arbitrary
# litellm_params are ever read into a response.  Benchmark fetching lives in
# benchmarks.py (fixed public sources, per-source snapshots, no AA scraping).

def _litellm_config_path() -> str | None:
    """Return a configured nonblank LiteLLM path without checking readability."""
    path = (LITELLM_CONFIG_FILE or "").strip()
    return path or None


_MODE_INFERENCE = (
    ("embedding", ("embed",)),
    ("audio_transcription",
     ("audio", "voxtral", "transcribe", "speech", "tts", "whisper")),
    ("image_generation",
     ("image", "dall-e", "dalle", "flux", "diffusion", "imagen")),
)
def _route_mode(explicit: str | None, upstream_model: str) -> str:
    """model_info.mode when configured, else a conservative identifier inference."""
    if explicit:
        return explicit
    identity = upstream_model.split("/", 1)[1] if "/" in upstream_model else upstream_model
    lowered = identity.lower()
    for mode, tokens in _MODE_INFERENCE:
        if any(token in lowered for token in tokens):
            return mode
    return "chat"


def _read_litellm_inventory() -> tuple[list[dict] | None, str | None]:
    """Read LiteLLM routes grouped by exact upstream model ID and mode.

    Returns (models, error).  Each model is
    {"name", "upstream_model", "provider", "mode", "routes": [{"name", "provider"}]}.
    ``name`` is the first configured public alias in that group; every alias
    with the same upstream ID and mode is retained in ``routes``.  ``provider``
    is the LiteLLM transport prefix (for example openai/ may front any vendor,
    so it is not treated as the model developer).

    Grouping by mode as well as upstream ID keeps a chat and an embedding route
    that share one upstream ID in separate entries.  Otherwise the first
    configured row's mode would leak onto the other route, and reversing the
    configuration order would flip which route receives stock scores.
    """
    config_path = _litellm_config_path()
    if not config_path:
        return None, "not configured"
    try:
        with open(config_path, encoding="utf-8") as config_file:
            config_text = config_file.read()
    except OSError:
        return None, "configuration unavailable"
    except UnicodeError:
        return None, "invalid configuration"

    try:
        config = yaml.safe_load(config_text)
    except yaml.YAMLError:
        return None, "invalid configuration"

    if not isinstance(config, dict) or not isinstance(config.get("model_list"), list):
        return None, "invalid configuration"

    grouped: dict[tuple[str, str], dict] = {}
    for row in config["model_list"]:
        if not isinstance(row, dict):
            return None, "invalid configuration"
        alias = row.get("model_name")
        params = row.get("litellm_params")
        if (not isinstance(alias, str) or not alias.strip() or len(alias.strip()) > 200
                or not isinstance(params, dict)
                or not isinstance(params.get("model"), str)
                or not params["model"].strip() or len(params["model"].strip()) > 300):
            return None, "invalid configuration"
        alias = alias.strip()
        upstream_model = params["model"].strip()

        model_info = row.get("model_info")
        explicit_mode = None
        benchmark_names = None
        benchmark_scores = None
        if model_info is not None:
            if not isinstance(model_info, dict):
                return None, "invalid configuration"
            raw_mode = model_info.get("mode")
            if raw_mode is not None:
                if not isinstance(raw_mode, str) or len(raw_mode.strip()) > 64:
                    return None, "invalid configuration"
                explicit_mode = raw_mode.strip().lower() or None
            benchmark_names = model_info.get("benchmark_names")
            if benchmark_names is not None and not (
                    isinstance(benchmark_names, dict)
                    and all(source in benchmarks.SOURCE_NAMES
                            and isinstance(name, str) and 0 < len(name.strip()) <= 200
                            for source, name in benchmark_names.items())):
                return None, "invalid configuration"

            benchmark_scores = model_info.get("benchmark_scores")
            if benchmark_scores is not None and not (
                    isinstance(benchmark_scores, dict)
                    and all(key in benchmarks.METRIC_BY_KEY
                            and isinstance(score, dict) and set(score) == {"value", "by"}
                            and benchmarks._is_number(score["value"])
                            and 0 <= score["value"] <= (
                                100 if benchmarks.METRIC_BY_KEY[key].unit == "pct" else 1000)
                            and isinstance(score["by"], str)
                            and 0 < len(score["by"].strip()) <= 100
                            for key, score in benchmark_scores.items())):
                return None, "invalid configuration"

        if "/" in upstream_model and upstream_model.split("/", 1)[0]:
            provider = upstream_model.split("/", 1)[0]
        else:
            provider = "unknown"
        mode = _route_mode(explicit_mode, upstream_model)

        group_key = (upstream_model, mode)
        model = grouped.get(group_key)
        if model is None:
            model = {
                "name": alias,
                "upstream_model": upstream_model,
                "provider": provider,
                "mode": mode,
                "routes": [],
            }
            grouped[group_key] = model
        if benchmark_names is not None and "benchmark_names" not in model:
            model["benchmark_names"] = {
                source: name.strip() for source, name in benchmark_names.items()}
        if benchmark_scores is not None and "benchmark_scores" not in model:
            model["benchmark_scores"] = benchmark_scores
        route = {"name": alias, "provider": provider}
        if route not in model["routes"]:
            model["routes"].append(route)

    return list(grouped.values()), None


def get_ai_services() -> dict:
    """Read the AI Services contract immediately from local state.

    No read, including a missing or stale snapshot, schedules upstream work.
    Only the guarded manual refresh action can reserve a daily refresh run.
    """
    inventory, error = _read_litellm_inventory()
    state = benchmarks.read_state()
    payload = benchmarks.build_payload(inventory or [], state)
    payload["refreshing"] = benchmarks.is_refreshing()
    payload["refresh_policy"] = benchmarks.refresh_policy()
    if error is not None:
        payload["error"] = error
    return payload


def fetch_benchmarks() -> dict:
    """Compatibility wrapper: request one guarded background benchmark refresh."""
    if not (_litellm_config_path() or _read_opencode_go_key()):
        return {"ok": False, "error": "not configured"}
    return benchmarks.request_refresh()


def fetch_opencode_go_benchmarks() -> dict:
    """Legacy OpenCode-only fetch action; same guarded refresh under the hood."""
    if not _read_opencode_go_key():
        return {"ok": False, "error": "not configured"}
    return fetch_benchmarks()


# ── Shelly Plus Plug ──────────────────────────────────────────────────────────
# Energy tracker (90 s loop):    records *finished* minutes from the Shelly's
#                                by_minute payload into _energy_data and
#                                persists to disk — nothing else.
# get_shelly_stats():            always fetches live data fresh from the plug,
#                                then merges today/yesterday kWh from memory.
# This keeps the live display snappy while energy bookkeeping stays accurate.
# The 90 s interval matters: a finished minute stays in the payload for only
# ~120 s, so slower polling permanently loses minutes and under-counts energy.

import json
import datetime as _dt

_ENERGY_FILE = os.getenv("HOMELAB_ENERGY_FILE", os.path.expanduser("~/.homelab_energy.json"))

# In-memory energy accumulator.  Only the background energy-tracker thread
# writes to this dict, and the request handler only reads it.  Single-process,
# so no lock is needed.
_energy_data: dict = {
    "today":           "",    # YYYY-MM-DD
    "today_wh":        0.0,
    "yesterday":       "",
    "yesterday_wh":    0.0,
    "_last_minute_ts": 0,     # unix ts (minute start) of last committed minute
    "today_history":   [],    # [[minute_ts, wh], ...] per-minute energy samples
    "daily":           {},    # {YYYY-MM-DD: wh} finished-day totals, newest 30 kept
    "daily_min_w":     {},    # {YYYY-MM-DD: W} finished-day min watts, newest 30 kept
}


def _check_energy_file() -> None:
    """Warn once if the energy file path is a directory (common mistake when
    a Docker volume mount created a directory at that path) or otherwise
    not writable."""
    if os.path.isdir(_ENERGY_FILE):
        print(
            f"[homelab_core] WARNING: HOMELAB_ENERGY_FILE={_ENERGY_FILE!r} is a "
            f"directory; energy data will NOT be persisted. Remove the directory "
            f"(or fix the volume mount) and restart the container.",
            flush=True,
        )


def _load_energy() -> None:
    try:
        with open(_ENERGY_FILE) as f:
            saved = json.load(f)
        saved.setdefault("today_history", [])
        saved.setdefault("daily", {})
        saved.setdefault("daily_min_w", {})
        # Drop history samples that don't belong to the stored day (safety net
        # against corrupted or hand-edited files).
        day = saved.get("today", "")
        day_start = 0
        if day:
            try:
                day_start = _dt.datetime.fromisoformat(day).timestamp()
            except ValueError:
                day = ""
        if day:
            saved["today_history"] = [
                s for s in saved["today_history"]
                if isinstance(s, (list, tuple)) and len(s) == 2
                and isinstance(s[0], (int, float)) and s[0] >= day_start
            ]
        else:
            saved["today_history"] = []
        # Validate daily: must be a dict of {date_str: numeric_wh}.
        raw_daily = saved.get("daily", {})
        if isinstance(raw_daily, dict):
            saved["daily"] = {
                k: v for k, v in raw_daily.items()
                if isinstance(k, str) and isinstance(v, (int, float))
            }
        else:
            saved["daily"] = {}
        # Validate daily_min_w: must be a dict of {date_str: numeric_w}.
        raw_min_w = saved.get("daily_min_w", {})
        if isinstance(raw_min_w, dict):
            saved["daily_min_w"] = {
                k: v for k, v in raw_min_w.items()
                if isinstance(k, str) and isinstance(v, (int, float))
            }
        else:
            saved["daily_min_w"] = {}
        # Resume from the newest committed minute (minute start) so a restart
        # does not re-ingest minutes that were already stored.
        saved["_last_minute_ts"] = max(
            (
                (int(s[0]) // 60) * 60
                for s in saved["today_history"]
                if isinstance(s, (list, tuple)) and len(s) == 2
                and isinstance(s[0], (int, float))
            ),
            default=0,
        )
        _energy_data.update(saved)
    except FileNotFoundError:
        pass
    except (IsADirectoryError, PermissionError) as exc:
        print(f"[homelab_core] energy file not readable: {exc}", flush=True)
    except Exception:
        pass


def _save_energy() -> None:
    temporary = None
    try:
        directory = os.path.dirname(_ENERGY_FILE) or "."
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".energy-", dir=directory)
        with os.fdopen(fd, "w") as f:
            json.dump(_energy_data, f, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, _ENERGY_FILE)
    except Exception as exc:
        _log.warning("Energy persistence failed (%s); previous history retained", type(exc).__name__)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError as exc:
                _log.warning("Energy temporary file cleanup failed (%s)", type(exc).__name__)


def _prune_days(mapping: dict) -> None:
    """Keep only the newest 30 entries of a {date: value} mapping."""
    for old in sorted(mapping)[:max(0, len(mapping) - 30)]:
        del mapping[old]


def _commit_finished_day() -> None:
    """Commit the day currently in `today` to the daily maps and reset it."""
    if _energy_data["today"]:
        _energy_data["yesterday"]    = _energy_data["today"]
        _energy_data["yesterday_wh"] = _energy_data["today_wh"]
        daily = _energy_data.setdefault("daily", {})
        daily[_energy_data["today"]] = round(_energy_data["today_wh"], 3)
        _prune_days(daily)
        # Commit this day's minimum watts before the history is cleared
        # (w = wh-per-minute * 60, same conversion as get_shelly_history).
        hist_w = [
            float(wh) * 60.0
            for _, wh in _energy_data["today_history"]
            if isinstance(wh, (int, float))
        ]
        if hist_w:
            min_w = _energy_data.setdefault("daily_min_w", {})
            min_w[_energy_data["today"]] = round(min(hist_w), 1)
            _prune_days(min_w)
    _energy_data["today_wh"] = 0.0
    _energy_data["today_history"] = []


def _add_sample(ts: int, wh_mwh: float) -> None:
    """Add one finished minute to the current day's total and history."""
    _energy_data["today_wh"] = round(_energy_data["today_wh"] + wh_mwh / 1000.0, 3)
    hist = _energy_data["today_history"]
    hist.append([ts, round(wh_mwh / 1000.0, 5)])   # mWh → Wh
    # Cap at one full day of samples (safety net; rollover clears it anyway).
    if len(hist) > 1440:
        del hist[:len(hist) - 1440]


def _accumulate(by_minute: list, minute_ts: int) -> bool:
    """Record *finished* minutes from a Shelly by_minute payload.

    `by_minute` holds [0] = the minute still in progress, [1] and [2] =
    finished minutes.  Only finished minutes are recorded: element [0] holds
    just the energy so far into the current minute, so treating it as a full
    minute scales both its watts and its energy by (elapsed/60).

    Every finished minute is committed exactly once, documented by its start
    timestamp.  Returns True when something changed (so the caller persists).

    NOTE: a finished minute stays in the payload for only ~120 s (60 s as [1],
    then 60 s as [2]) before it scrolls away, so the caller must poll well
    under that — see _energy_tracker_loop().
    """
    if not by_minute or not minute_ts or len(by_minute) < 2:
        return False
    cur_min = int(minute_ts) // 60
    last_ts = int(_energy_data.get("_last_minute_ts") or 0)

    # Finished minutes, oldest first; never re-commit one already stored.
    commits: list[tuple[int, float]] = []
    for i, value in enumerate(by_minute[1:3], start=1):
        if not isinstance(value, (int, float)):
            continue
        ts = (cur_min - i) * 60
        if ts > last_ts:
            commits.append((ts, float(value)))
    if not commits:
        return False
    commits.sort()

    changed = False
    for ts, wh_mwh in commits:
        day = _dt.datetime.fromtimestamp(ts).date().isoformat()
        if day == _energy_data["today"]:
            _add_sample(ts, wh_mwh)
            changed = True
        elif day > (_energy_data["today"] or ""):
            # First minute of a new day: close out the old one, then record.
            _commit_finished_day()
            _energy_data["today"] = day
            _add_sample(ts, wh_mwh)
            changed = True
        elif day == _energy_data["yesterday"]:
            # Straggler from just before midnight that arrived after the
            # rollover — add it to the day that was already committed.
            _energy_data["yesterday_wh"] = round(
                _energy_data["yesterday_wh"] + wh_mwh / 1000.0, 3)
            daily = _energy_data.setdefault("daily", {})
            if day in daily:
                daily[day] = round(float(daily[day]) + wh_mwh / 1000.0, 3)
            changed = True
        _energy_data["_last_minute_ts"] = ts
    return changed


def _energy_tracker_loop() -> None:
    """Background loop: poll every 90 s purely for energy accumulation.

    The interval is tied to the Shelly's payload: each finished minute is only
    available for ~120 s (60 s as by_minute[1], then 60 s as by_minute[2]).
    Polling at 180 s dropped one minute per cycle — permanently under-counting
    energy and recording fake-low watts from the partial current minute.
    """
    if not SHELLY_PLUG_URL:
        return
    _check_energy_file()
    _load_energy()
    while True:
        time.sleep(90)
        try:
            r = requests.get(
                f"{SHELLY_PLUG_URL}/rpc/Switch.GetStatus?id=0",
                timeout=5,
            )
            if r.ok:
                ae = r.json().get("aenergy", {})
                if _accumulate(ae.get("by_minute", []), ae.get("minute_ts", 0)):
                    _save_energy()
        except Exception:
            pass


def start_energy_tracker() -> None:
    """Start the background energy accumulation thread.
    Call once at startup in main.py.
    """
    threading.Thread(target=_energy_tracker_loop, daemon=True).start()


def _avg_7d() -> tuple[float | None, int]:
    """Average Wh per finished day over the last up-to-7 days (today excluded).

    Returns (avg_wh, days_used); (None, 0) until at least one finished day
    is recorded.  While fewer than 7 days of history exist, the average is
    computed over the days available.
    """
    daily = _energy_data.get("daily", {})
    recent = sorted(daily)[-7:]
    if not recent:
        return None, 0
    avg_wh = sum(float(daily[d]) for d in recent) / len(recent)
    return round(avg_wh, 3), len(recent)


def _min_7d() -> tuple[float | None, int]:
    """Min watts recorded on any of the last up-to-7 finished days (today excluded).

    Returns (min_w, days_with_data); (None, 0) until at least one finished day
    with history samples is recorded.  Days are only present in daily_min_w if
    they had at least one sample, so days_with_data may be < 7 while data
    accumulates.
    """
    min_w = _energy_data.get("daily_min_w", {})
    recent = sorted(min_w)[-7:]
    if not recent:
        return None, 0
    return round(min(float(min_w[d]) for d in recent), 1), len(recent)


def get_shelly_stats() -> dict:
    """Fetch live Shelly stats and merge in today/yesterday kWh from memory."""
    if not SHELLY_PLUG_URL:
        return {"error": "not configured"}
    try:
        r = requests.get(
            f"{SHELLY_PLUG_URL}/rpc/Switch.GetStatus?id=0",
            timeout=3,
        )
        if r.ok:
            d = r.json()
            today_kwh     = round(_energy_data["today_wh"]     / 1000, 4)
            yesterday_kwh = round(_energy_data["yesterday_wh"] / 1000, 4)
            yesterday_str = _energy_data["yesterday"]
            avg_7d_wh, avg_7d_days = _avg_7d()
            min_7d_w, min_7d_days = _min_7d()
            return {
                "output":         d.get("output", False),
                "apower":         round(d.get("apower",  0.0), 1),
                "voltage":        round(d.get("voltage", 0.0), 1),
                "current":        round(d.get("current", 0.0), 3),
                "today_kwh":      today_kwh,
                "yesterday_kwh":  yesterday_kwh if yesterday_str else None,
                "yesterday_date": yesterday_str,
                "avg_7d_kwh":     round(avg_7d_wh / 1000, 4) if avg_7d_wh is not None else None,
                "avg_7d_days":    avg_7d_days,
                "min_7d_w":       min_7d_w,
                "min_7d_days":    min_7d_days,
            }
    except Exception:
        pass
    return {"error": "unavailable"}



def get_shelly_history() -> dict:
    """Return today's per-minute energy samples, converted to average watts.

    The tracker stores [minute_ts, wh_per_minute]; watt = wh * 60.
    day_start_ts is the unix ts of server-local midnight, so the client can
    align the chart's 00:00–24:00 axis to the server's day.
    """
    samples = [
        [int(ts), round(float(wh) * 60.0, 1)]
        for ts, wh in _energy_data.get("today_history", [])
        if isinstance(wh, (int, float))
    ]
    today = _energy_data.get("today", "")
    try:
        day_start_ts = int(_dt.datetime.fromisoformat(today).timestamp()) if today else 0
    except ValueError:
        day_start_ts = 0
    return {
        "date":        today,
        "day_start_ts": day_start_ts,
        "samples":     samples,
    }


def shelly_power_cycle(shelly_url: str, delay_s: int = 10) -> tuple[bool, str]:
    """Turn the Shelly plug off then back on after delay_s seconds.

    Uses Switch.Set with toggle_after so the timer runs ON the device itself —
    it will restore power even if the network (e.g. the router) is rebooting.
    """
    try:
        r = requests.get(
            f"{shelly_url}/rpc/Switch.Set",
            params={"id": 0, "on": "false", "toggle_after": delay_s},
            timeout=5,
        )
        if r.ok:
            return True, f"off → on in {delay_s}s"
        return False, f"HTTP {r.status_code}"
    except Exception as exc:
        _log.warning("Shelly power request failed (%s)", type(exc).__name__)
        return False, "Shelly request failed"


# ── Shelly Plug 2 (simple on/off, no energy tracking) ─────────────────────────

def get_shelly2_state() -> dict:
    """Return {output: bool} for the second Shelly plug, or {error: ...}."""
    if not SHELLY_PLUG_2_URL:
        return {"error": "not configured"}
    try:
        r = requests.get(
            f"{SHELLY_PLUG_2_URL}/rpc/Switch.GetStatus?id=0",
            timeout=3,
        )
        if r.ok:
            d = r.json()
            return {"output": d.get("output", False)}
    except Exception:
        pass
    return {"error": "unavailable"}

def shelly2_toggle() -> tuple[bool, str]:
    """Toggle the second Shelly plug on/off."""
    try:
        r = requests.get(
            f"{SHELLY_PLUG_2_URL}/rpc/Switch.Toggle?id=0",
            timeout=5,
        )
        if r.ok:
            output = r.json().get("output", None)
            label = "on" if output else "off"
            return True, f"plug 2 → {label}"
        return False, f"HTTP {r.status_code}"
    except Exception as exc:
        _log.warning("Shelly toggle failed (%s)", type(exc).__name__)
        return False, "Shelly request failed"


# ── Startup helper ────────────────────────────────────────────────────────────

def prime_counters() -> None:
    """Call once at startup to initialise rolling counters and probe static info."""
    psutil.cpu_percent(interval=0.1)
    net_speed()
    # Probe the system once so the first request doesn't pay the cost
    get_system_info()


# ── GPU stats (AMD via sysfs) ─────────────────────────────────────────────────

def get_gpu_stats() -> dict | None:
    """Return AMD GPU stats read from sysfs, or None if not available.

    All sysfs discovery is cached in :class:`SystemInfo`; this function only
    reads the live counter files.  Reports:
      - temp    (junction if available, else edge)  °C
      - fan_rpm / fan_pct (from fan1_input / pwm1)
      - power_w (power1_instantaneous, else power1_average; µW → W)
      - usage   (gpu_busy_percent, 3-sample rolling mean, 0–100)
    """
    paths = get_system_info().amd_gpu
    if paths is None:
        return None

    def _read(path: str | None) -> str | None:
        if path is None:
            return None
        try:
            return open(path).read().strip()
        except Exception:
            return None

    temp_raw  = _read(paths.temp_junction) or _read(paths.temp_edge)
    fan_raw   = _read(paths.fan_rpm)
    pwm_raw   = _read(paths.fan_pwm)
    # power1_instantaneous is the latest driver sample (no moving average);
    # power1_average is the driver's sliding-window mean — fall back to it
    # when the instantaneous file isn't exposed by the firmware/driver.
    power_raw = _read(paths.power_inst) or _read(paths.power)
    usage_raw = _read(paths.usage)

    # VRAM (bytes → GB)
    vram_total_b = _read(paths.vram_total)
    vram_used_b  = _read(paths.vram_used)
    vram_pct     = None
    if vram_total_b and vram_used_b:
        try:
            vram_pct = round(int(vram_used_b) / int(vram_total_b) * 100, 1)
        except (ValueError, ZeroDivisionError):
            pass

    temp       = round(int(temp_raw) / 1000, 1) if temp_raw else None
    fan_rpm    = int(fan_raw) if fan_raw else None
    
    # Calculate fan percentage using actual RPM when available (more accurate than PWM duty cycle)
    if paths.fan_max and fan_raw:
        try:
            fan_pct = round(int(fan_raw) / paths.fan_max * 100, 1)
        except ValueError:
            fan_pct = None
    elif pwm_raw is not None:
        fan_pct = round(int(pwm_raw) / 255.0 * 100, 1)
    else:
        fan_pct = None
        
    power_w    = round(int(power_raw) / 1_000_000, 1) if power_raw else None

    # gpu_busy_percent is a ~1 s driver-side window that still dips for
    # ~2.5 s even under sustained llama decode — a 3-sample window
    # (≈6 s @ 2 s poll) absorbs those dips without the old 12-sample
    # (≈24 s) sluggishness.
    usage: float | int | None = None
    if usage_raw is not None:
        try:
            new_val = int(usage_raw)
        except ValueError:
            pass
        else:
            _window = getattr(get_system_info(), '_gpu_usage_window', None)
            if _window is None:
                # Lazy-init the smoothing window on first use
                _window = list[int]()
                object.__setattr__(get_system_info(), '_gpu_usage_window', _window)
            _window.append(new_val)
            if len(_window) > 3:
                del _window[0]
            usage = sum(_window) / len(_window)

    if all(v is None for v in (temp, fan_rpm, fan_pct, power_w)):
        return None

    return {
        "temp":         temp,
        "fan_rpm":      fan_rpm,
        "fan_pct":      fan_pct,
        "power_w":      power_w,
        "usage":        usage,
        "vram_used_gb": round(int(vram_used_b) / 1024**3, 1) if vram_used_b else None,
        "vram_total_gb": round(int(vram_total_b) / 1024**3, 1) if vram_total_b else None,
        "vram_pct":     vram_pct,
    }


# ── Ollama ─────────────────────────────────────────────────────────────────────

def get_ollama_model() -> list[dict] | dict:
    """Loaded Ollama models; [] when unconfigured, {'error': ...} when down."""
    if not OLLAMA_URL:
        return []
    try:
        r = requests.get(f"{OLLAMA_URL}/api/ps", timeout=3)
        if r.ok:
            return [
                {
                    "name":    m.get("name", ""),
                    "size_gb": round(m.get("size", 0) / 1e9, 1),
                }
                for m in r.json().get("models", [])
            ]
    except Exception:
        pass
    return {"error": "unavailable"}


# ── llama.cpp server (llama-server) ─────────────────────────────────────────────
# Live view of what the local LLM is doing. Two plain-HTTP sources (no docker
# socket needed):
#   /metrics — Prometheus counters/gauges. Updated only at request *completion*,
#              so it carries lifetime totals, lifetime averages and the
#              speculative-decode stats, plus a delta fallback for short
#              requests that finish between two polls.
#   /slots   — per-slot progress (n_decoded, n_prompt_tokens_processed) that
#              updates in real time; source of live tok/s while generating.

_LLM_TRACKED = (
    "llamacpp:tokens_predicted_total", "llamacpp:tokens_predicted_seconds_total",
    "llamacpp:prompt_tokens_total", "llamacpp:prompt_seconds_total",
)
# Radiance publishes vLLM's metric names instead of llamacpp:'s — its own
# counter set for restart detection and window deltas.
_LLM_TRACKED_VLLM = (
    "vllm:generation_tokens_total", "vllm:prompt_tokens_total",
    "vllm:prefix_cache_hits_total",
    "vllm:inter_token_latency_seconds_sum", "vllm:inter_token_latency_seconds_count",
    "vllm:time_to_first_token_seconds_sum",
)
# Radiance also counts prefilled tokens live, as each chunk is queued.
_LLM_TRACKED_RADIANCE = _LLM_TRACKED_VLLM + ("radiance:prefill_tokens_total",)
# Pyroclast: llama.cpp's names, plus the live counts from its /stats.
_LLM_TRACKED_PYROCLAST = _LLM_TRACKED + ("pyroclast:written", "pyroclast:read", "pyroclast:read_ms")
_LLM_LAST: dict[str, float] = {}
_LLM_SCRAPE = {"t": 0.0}  # wall time of the previous scrape (vLLM has no /slots)
_LLM_SLOT = {"id_task": None, "t": 0.0, "n_decoded": 0, "n_prompt": 0}
_LLM_AVG: dict[str, float] = {}  # *_tokens_seconds gauges read 0 mid-request
_LLM_COUNTERS: dict[str, float] = {}  # immediately preceding cumulative counters
_LLM_ACTIVE = {"name": None}     # which instance the cached baselines belong to

# Radiance containers and the LiteLLM model each one serves.
_RADIANCE_MODELS = {
    "radiance-glimmer": {"litellm_model": "muse-glimmer"},
    "radiance-qwen4": {},  # manual fallback, no LiteLLM route
}
_PYROCLAST_MODELS = {
    "pyroclast-nano": "mistral-5-nano-ultra",
    "pyroclast-qwen4": "qwen4-35b",
}

def _radiance_as_vllm(m: dict[str, float]) -> dict[str, float]:
    """Rename Radiance's counters to what _vllm_stats reads.

    Radiance uses vLLM's names too, but its vllm:* token and latency counters
    only move when a request finishes, and its inter_token_latency histogram
    counts requests, not tokens. Live generation comes from radiance:*, the
    average speed from completed tokens over completed decode time.
    """
    out = dict(m)
    for source, target in (
        ("vllm:request_decode_time_seconds_sum", "vllm:inter_token_latency_seconds_sum"),
        ("vllm:generation_tokens_total", "vllm:inter_token_latency_seconds_count"),
        ("radiance:decode_tokens_total", "vllm:generation_tokens_total"),
        ("radiance:draft_tokens_total", "vllm:spec_decode_num_draft_tokens_total"),
        ("radiance:draft_accepted_total", "vllm:spec_decode_num_accepted_tokens_total"),
    ):
        if source in m:
            out[target] = m[source]
        else:
            out.pop(target, None)
    return out

def _radiance_prefill(stats: dict, m: dict[str, float], prev: dict[str, float]) -> None:
    """Replace the prefill figures and phase that _vllm_stats derived.

    vLLM's way, uncached prompt tokens over TTFT, does not work here: Radiance
    counts cache hits when a request starts, but its tokens and TTFT when it
    ends. The live speed is Radiance's own gauge, timed on GPU completion; it
    fades once the engine idles, so it only counts while a request runs. The
    average is all prefilled tokens over the time of every engine step that was
    not decode-only. Over one poll that ratio is far off, because chunks are
    counted when queued and the last step waits for the card.
    """
    seconds = (m.get("radiance:engine_step_seconds_total", 0)
               - m.get("radiance:engine_step_seconds_decode_total", 0))
    tokens = m.get("radiance:prefill_tokens_total", 0)
    stats["prompt_tps_avg"] = tokens / seconds if tokens > 0 and seconds > 0 else None

    prefilled = tokens - prev.get("radiance:prefill_tokens_total", 0) if prev else 0
    live = m.get("radiance:prefill_tokens_per_second", 0)
    # no new tokens and no output either: the card is still on queued chunks
    prefilling = (stats["requests_processing"] > 0 and live > 0
                  and (prefilled > 0 or stats["phase"] != "generation"))
    stats["prompt_tps"] = live if prefilling else None
    if stats["phase"] != "generation":
        if prefilling:
            stats["phase"] = "prompt"
        elif stats["phase"] == "prompt":  # a request just ended
            stats["phase"] = "processing" if stats["requests_processing"] else "idle"

def _strata_stats(m: dict[str, float], name: str) -> dict:
    """Strata's Nano, from its live gauges.

    Its vllm:* token counters only move when a request ends, and its latency
    histograms count requests, not tokens. So the current speeds are Strata's
    live gauges, and the averages are completed tokens over its own timers.
    """
    # Both gauges are always present, even while idle. A JSON /metrics
    # response or a partial scrape must not hide a later server in the list.
    for gauge in ("vllm:num_requests_running", "vllm:num_requests_waiting"):
        value = m.get(gauge, math.nan)
        if not math.isfinite(value) or value < 0 or not float(value).is_integer():
            raise ValueError(f"invalid Strata gauge: {gauge}")
    live_gen = m.get("strata:live_tok_s", 0)
    reading = m.get("strata:live_prompt_read", 0) > 0
    live_prefill = m.get("strata:live_prefill_tok_s_mean", 0)
    running = int(m["vllm:num_requests_running"])
    if live_gen > 0:
        phase = "generation"
    elif reading:
        phase = "prompt"
    else:
        phase = "processing" if running else "idle"

    generated = m.get("vllm:generation_tokens_total", 0)
    prompt = m.get("vllm:prompt_tokens_total", 0)
    hits = m.get("vllm:prefix_cache_hits_total", 0)
    queries = m.get("vllm:prefix_cache_queries_total", 0)
    decode_s = m.get("strata:totals_decode_seconds_total", 0)
    prompt_s = m.get("strata:totals_prompt_seconds_total", 0)
    draft = m.get("vllm:spec_decode_num_draft_tokens_total", 0)
    accepted = m.get("vllm:spec_decode_num_accepted_tokens_total", 0)
    stats = {
        "server":              name,
        "running":             True,
        "phase":               phase,
        "gen_tps":             live_gen if live_gen > 0 else None,
        "gen_tps_avg":         generated / decode_s if generated > 0 and decode_s > 0 else None,
        "prompt_tps":          live_prefill if reading and live_prefill > 0 else None,
        "prompt_tps_avg":      (prompt - hits) / prompt_s if prompt > hits and prompt_s > 0 else None,
        "tokens_predicted":    int(generated),
        "prompt_tokens":       int(prompt),
        "requests_processing": running,
        "requests_deferred":   int(m["vllm:num_requests_waiting"]),
        "draft_accept":        accepted / draft if draft > 0 else None,
        "draft_tokens":        int(draft),
        "cache_hit":           hits / queries if queries > 0 else None,
    }
    if any(isinstance(v, float) and not math.isfinite(v) for v in stats.values()):
        raise ValueError("non-finite Strata reading")
    return stats

def _pyroclast_live(stats: dict, m: dict[str, float]) -> dict:
    """Add the live counts of Pyroclast's /stats to its /metrics; return /stats.

    The llamacpp: counters only move when a request ends. /stats counts written
    tokens as they come and read tokens after every portion of a prompt.
    """
    read, read_ms = stats["read"]
    live = {"pyroclast:written": stats["tokens_total"], "pyroclast:read": read,
            "pyroclast:read_ms": read_ms, "pyroclast:decoding": stats["decoding"],
            "pyroclast:active": stats["active"]}
    for value in live.values():
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid Pyroclast reading")
    if "llamacpp:tokens_predicted_total" not in m:
        raise ValueError("invalid Pyroclast metrics")
    m.update(live)
    # what is used later, outside the probe's error handling
    last = stats.get("last") or {}
    used = [*m.values(), last.get("draft_n", 0), last.get("draft_n_accepted", 0)]
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in used):
        raise ValueError("invalid Pyroclast reading")
    return stats

def _pyroclast_stats(stats: dict, m: dict[str, float], prev: dict[str, float],
                     name: str, dt: float) -> dict:
    """Pyroclast's Nano on the llama card. Speeds are those of all slots together."""
    written = m["pyroclast:written"]
    new_written = written - prev.get("pyroclast:written", 0) if prev else 0
    new_read = m["pyroclast:read"] - prev.get("pyroclast:read", 0) if prev else 0
    new_read_ms = m["pyroclast:read_ms"] - prev.get("pyroclast:read_ms", 0) if prev else 0
    decoding = m["pyroclast:decoding"] > 0

    if decoding and prev.get("pyroclast:decoding", 0) > 0 and new_written > 0 and dt > 0.2:
        gen_tps = new_written / dt
    else:  # a request that began or ended inside the window: the server's own timing
        gen_tps = _live_rate(prev, m, "llamacpp:tokens_predicted_total",
                             "llamacpp:tokens_predicted_seconds_total")
    if decoding or new_written > 0:
        phase = "generation"
    elif stats.get("prompt") is not None or new_read > 0:
        phase = "prompt"
    elif m["pyroclast:active"] > 0:
        phase = "processing"
    else:
        phase = "idle"

    done = m.get("llamacpp:tokens_predicted_total", 0)
    done_s = m.get("llamacpp:tokens_predicted_seconds_total", 0)
    read, read_ms = m["pyroclast:read"], m["pyroclast:read_ms"]
    cached = m.get("llamacpp:prompt_tokens_cached_total", 0)
    asked = cached + m.get("llamacpp:prompt_tokens_total", 0)
    # drafting is only reported for the last finished request
    last = stats.get("last") or {}
    draft, accepted = last.get("draft_n", 0), last.get("draft_n_accepted", 0)
    return {
        "server":              name,
        "litellm_model":       _PYROCLAST_MODELS[name],
        "running":             True,
        "phase":               phase,
        "gen_tps":             gen_tps,
        "gen_tps_avg":         done / done_s if done > 0 and done_s > 0 else None,
        "prompt_tps":          new_read / new_read_ms * 1000 if new_read > 0 and new_read_ms > 0 else None,
        "prompt_tps_avg":      read / read_ms * 1000 if read > 0 and read_ms > 0 else None,
        "tokens_predicted":    int(written),
        "prompt_tokens":       int(read),
        "requests_processing": int(m.get("llamacpp:requests_processing", 0)),
        "requests_deferred":   int(m.get("llamacpp:requests_deferred", 0)),
        "draft_accept":        accepted / draft if draft > 0 else None,
        "draft_tokens":        int(draft),
        "cache_hit":           cached / asked if asked > 0 else None,
    }

def _llm_restarted(m: dict[str, float], tracked: tuple[str, ...] = _LLM_TRACKED) -> bool:
    """Detect a decrease from the previous scrape, even after an initial zero."""
    current = {k: m[k] for k in tracked if k in m}
    restarted = any(v < _LLM_COUNTERS.get(k, v) for k, v in current.items())
    _LLM_COUNTERS.update(current)
    return restarted

def _parse_prometheus(text: str) -> dict[str, float]:
    """Parse Prometheus text lines into {metric_name: value}.

    llama.cpp answers unlabeled, Radiance/vLLM label every series (model_name=…)
    — strip the {…} block so both dialects key by the bare metric name.
    Several series with one name collapse to the last line: fine for the
    single-model deployments behind this probe, wrong for multi-series labels.
    """
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line[0] in "# \t":
            continue
        name, brace, rest = line.partition("{")
        if brace:
            _, close, value = rest.partition("}")
            if not close:
                continue
        else:
            name, _, value = line.rpartition(" ")
        try:
            out[name.strip()] = float(value.strip())
        except ValueError:
            continue
    return out

def _live_rate(prev: dict[str, float], cur: dict[str, float], count: str, seconds: str) -> float | None:
    """Counter delta between scrapes → tokens/s since the last poll."""
    if count not in cur or seconds not in cur:
        return None
    d_count = cur[count]  - prev.get(count, 0)
    d_sec   = cur[seconds] - prev.get(seconds, 0)
    if prev and d_count > 0 and d_sec > 0:
        return d_count / d_sec
    return None

def _slot_rates(slots: list, now: float) -> tuple[float | None, float | None, str]:
    """Generation rate from the first processing slot → (gen_tps, prompt_tps, phase).

    Only generation is taken live from the slot: n_decoded advances once per
    decode step (~60 ms), so a 2 s poll sees many steps and the delta is a real
    rate.  n_prompt_tokens_processed however advances in whole llama_decode
    batches (n_batch = 2048 tokens ≈ 10 s at 200 tok/s), so prompt deltas are
    0 or ~2048 — dividing by the 2 s poll interval yields spikes of ~1000 t/s.
    Prompt rate must therefore come from the server-timed /metrics counters
    (handled by the caller's fallback), never from slot deltas.
    """
    act = next((s for s in slots if s.get("is_processing")), None)
    if act is None:
        _LLM_SLOT["id_task"] = None
        return None, None, ""
    task = act.get("id_task")
    nt   = act.get("next_token")
    ntd  = nt if isinstance(nt, dict) else (nt[0] if isinstance(nt, list) and nt else {})
    try:
        n_dec = int(ntd.get("n_decoded", 0) or 0)
    except (TypeError, ValueError):
        n_dec = 0
    n_pr  = act.get("n_prompt_tokens_processed", 0) or 0
    gen_tps = prompt_tps = None
    if _LLM_SLOT["id_task"] == task:        # same request → delta is the live rate
        dt = now - _LLM_SLOT["t"]
        if dt > 0.2:
            if n_dec > _LLM_SLOT["n_decoded"]:
                gen_tps = (n_dec - _LLM_SLOT["n_decoded"]) / dt
    _LLM_SLOT.update(id_task=task, t=now, n_decoded=n_dec, n_prompt=n_pr)
    return gen_tps, prompt_tps, ("generation" if n_dec > 0 else "prompt")

def _vllm_stats(m: dict[str, float], prev: dict[str, float], name: str, dt: float) -> dict:
    """Map vLLM-named counters (Radiance, renamed) onto the llama card's fields.

    The generation counter may lag requests that are still in flight, so its
    deltas only reflect tokens reported between scrapes. Window averages
    come from the *_seconds
    histograms: Δcount/Δsum is mean tokens/s for inter-token latency, and the
    cumulative ratio serves as the idle-time fallback, mirroring the lifetime
    averages llama.cpp exposes.
    """
    gen    = m.get("vllm:generation_tokens_total", 0)
    prompt = m.get("vllm:prompt_tokens_total", 0)
    d_gen    = gen    - prev.get("vllm:generation_tokens_total", 0) if prev else 0
    d_prompt = prompt - prev.get("vllm:prompt_tokens_total", 0) if prev else 0

    gen_tps    = d_gen / dt    if dt > 0.2 and d_gen    > 0 else None

    itl_sum = m.get("vllm:inter_token_latency_seconds_sum", 0)
    itl_cnt = m.get("vllm:inter_token_latency_seconds_count", 0)
    d_itl_sum = itl_sum - prev.get("vllm:inter_token_latency_seconds_sum", 0) if prev else itl_sum
    d_itl_cnt = itl_cnt - prev.get("vllm:inter_token_latency_seconds_count", 0) if prev else itl_cnt
    gen_avg = d_itl_cnt / d_itl_sum if d_itl_cnt > 0 and d_itl_sum > 0 else None
    if gen_avg is None and itl_cnt > 0 and itl_sum > 0:
        gen_avg = itl_cnt / itl_sum  # idle window → lifetime ratio, like llama.cpp's gauge

    # prefill speed over the window, counting only tokens that actually ran
    # through prefill: prefix-cache hits sit in prompt_tokens_total but cost
    # ~no time (an agent session re-sends cached context at >90% hits, so
    # dividing ALL prompt tokens by TTFT time reads tens of thousands of t/s)
    hits = m.get("vllm:prefix_cache_hits_total", 0)
    d_hits = hits - prev.get("vllm:prefix_cache_hits_total", 0) if prev else 0
    d_uncached = d_prompt - d_hits
    ttft_sum = m.get("vllm:time_to_first_token_seconds_sum", 0)
    d_ttft_sum = ttft_sum - prev.get("vllm:time_to_first_token_seconds_sum", 0) if prev else ttft_sum
    if d_uncached > 0 and d_ttft_sum > 0:
        prompt_tps = prompt_avg = d_uncached / d_ttft_sum
    else:
        # window without a timed prefill: still count only uncached tokens —
        # the old all-prompt-tokens fallback read 15k t/s on cached agent prompts
        prompt_tps = d_uncached / dt if dt > 0.2 and d_uncached > 0 else None
        prompt_avg = None
    if prompt_avg:
        _LLM_AVG["prompt"] = prompt_avg

    running = m.get("vllm:num_requests_running", 0)
    waiting = m.get("vllm:num_requests_waiting", 0)
    if d_gen > 0:
        phase = "generation"
    elif d_prompt > 0:
        phase = "prompt"
    elif running > 0:
        phase = "processing"
    else:
        phase = "idle"

    draft    = m.get("vllm:spec_decode_num_draft_tokens_total", 0)
    accepted = m.get("vllm:spec_decode_num_accepted_tokens_total", 0)
    q_hits    = m.get("vllm:prefix_cache_hits_total", 0)
    q_queries = m.get("vllm:prefix_cache_queries_total", 0)
    return {
        "server":              name,
        "running":             True,
        "phase":               phase,
        "gen_tps":             gen_tps,
        "gen_tps_avg":         gen_avg or _LLM_AVG.get("gen"),
        "prompt_tps":          prompt_tps,
        "prompt_tps_avg":      prompt_avg or _LLM_AVG.get("prompt"),
        "tokens_predicted":    int(gen),
        "prompt_tokens":       int(prompt),
        "requests_processing": int(running),
        "requests_deferred":   int(waiting),
        "draft_accept":        (accepted / draft) if draft > 0 else None,
        "draft_tokens":        int(draft),
        "cache_hit":           (q_hits / q_queries) if q_queries > 0 else None,
    }


def get_llama() -> dict:
    """Scrape /metrics (+ /slots where available) from whichever LLM is up.

    The Radiance containers are probed first and reuse the vLLM mapping after
    their counters are renamed; then Pyroclast and Strata. The
    relay serves all of them, so no key is sent from here.

    llama-server, llama-bolt and llama-companion expose the same llama.cpp
    metrics and normally only one runs at a time (they share the GPU), so
    probe them in order and use the first that responds.
    Returns ``{"server", "running", ...}`` or
    ``{"error": ...}`` — never the URL.
    """
    candidates = [(name, url.rstrip("/"), dialect) for name, url, dialect in (
        ("radiance-glimmer", RADIANCE_GLIMMER_URL, "radiance"),
        ("pyroclast-qwen4",  PYROCLAST_QWEN4_URL,  "pyroclast"),
        ("radiance-qwen4",   RADIANCE_QWEN4_URL,   "radiance"),
        ("pyroclast-nano",   PYROCLAST_NANO_URL,   "pyroclast"),
        ("strata-nano",      STRATA_NANO_URL,      "strata"),
        ("llama-server",    LLAMA_SERVER_URL,    "llamacpp"),
        ("llama-bolt",      LLAMA_BOLT_URL,      "llamacpp"),
        ("llama-companion", LLAMA_COMPANION_URL, "llamacpp"),
    ) if url]
    if not candidates:
        return {"error": "no llama server configured"}

    strata_stats = None
    for name, base, dialect in candidates:
        try:
            r = requests.get(f"{base}/metrics", timeout=3)
            r.raise_for_status()
            m = _parse_prometheus(r.text)
            slots = []
            if dialect == "strata":
                strata_stats = _strata_stats(m, name)
            elif dialect == "radiance":
                m = _radiance_as_vllm(m)
            elif dialect == "pyroclast":
                live = requests.get(f"{base}/stats", timeout=3)
                live.raise_for_status()
                pyroclast = _pyroclast_live(live.json(), m)
            else:
                slots = requests.get(f"{base}/slots", timeout=3).json()
                if not isinstance(slots, list):
                    slots = []
            break
        except Exception as exc:
            _log.debug("Llama probe failed (%s)", type(exc).__name__)
    else:
        _LLM_LAST.clear()
        _LLM_SCRAPE["t"] = 0.0
        return {"error": "llama servers unreachable"}

    tracked = {"llamacpp": _LLM_TRACKED, "radiance": _LLM_TRACKED_RADIANCE,
               "strata": (),  # Strata needs no deltas
               "pyroclast": _LLM_TRACKED_PYROCLAST}[dialect]
    if _LLM_ACTIVE["name"] != name:
        # A different instance answered than last time (they alternate) — its
        # counters belong to an independent process, so drop every derived
        # baseline instead of computing deltas across two servers.
        _LLM_LAST.clear(); _LLM_AVG.clear(); _LLM_COUNTERS.clear()
        _LLM_SCRAPE["t"] = 0.0
        _LLM_SLOT.update(id_task=None, t=0.0, n_decoded=0, n_prompt=0)
        _LLM_ACTIVE["name"] = name

    prev = dict(_LLM_LAST)
    _LLM_LAST.update({k: m[k] for k in tracked if k in m})
    if dialect == "pyroclast":  # a gauge: remembered, but its fall is no restart
        _LLM_LAST["pyroclast:decoding"] = m["pyroclast:decoding"]

    # If the server restarted, its counters reset to 0 — drop the old
    # process's cached averages and slot deltas so we don't surface stale data.
    if _llm_restarted(m, tracked):
        prev = {}  # never compute rates across a process restart
        _LLM_AVG.clear()
        _LLM_SCRAPE["t"] = 0.0
        _LLM_SLOT.update(id_task=None, t=0.0, n_decoded=0, n_prompt=0)

    now = time.monotonic()
    scrape_dt = now - _LLM_SCRAPE["t"] if _LLM_SCRAPE["t"] else 0.0
    _LLM_SCRAPE["t"] = now

    if strata_stats is not None:
        return strata_stats

    if dialect == "pyroclast":
        return _pyroclast_stats(pyroclast, m, prev, name, scrape_dt)

    if dialect == "radiance":
        stats = _vllm_stats(m, prev, name, scrape_dt)
        stats.update(_RADIANCE_MODELS[name])
        _radiance_prefill(stats, m, prev)
        return stats

    gen_tps, _, slot_phase = _slot_rates(slots, now)

    # /slots misses requests shorter than one poll — fall back to /metrics
    # counter deltas, which catch a completed request's burst (both counters
    # jump together at completion, so the delta is that request's true rate).
    # This is also the only honest prompt-rate source: the slot's
    # n_prompt_tokens_processed advances in whole decode batches (n_batch =
    # 2048), so a 2 s poll against it yields 0 / ~2048 → ~1000 t/s spikes.
    if gen_tps is None:
        gen_tps = _live_rate(prev, m, "llamacpp:tokens_predicted_total", "llamacpp:tokens_predicted_seconds_total")
    # prompt rate: server-timed counter delta across the scrape window — matches
    # the "prompt eval" log lines (d_count/d_sec == request's own average)
    prompt_tps = _live_rate(prev, m, "llamacpp:prompt_tokens_total", "llamacpp:prompt_seconds_total")

    d_gen    = m.get("llamacpp:tokens_predicted_total", 0) - prev.get("llamacpp:tokens_predicted_total", 0)
    d_prompt = m.get("llamacpp:prompt_tokens_total", 0) - prev.get("llamacpp:prompt_tokens_total", 0)
    if not prev:  # first scrape: no delta baseline yet
        d_gen = d_prompt = 0
    if slot_phase:
        phase = slot_phase
    elif d_gen > 0:
        phase = "generation"
    elif d_prompt > 0:
        phase = "prompt"
    elif m.get("llamacpp:requests_processing", 0) > 0:
        phase = "processing"
    else:
        phase = "idle"

    # the *_tokens_seconds gauges reset to 0 while a request is in flight —
    # surface the last real value instead so the average doesn't flicker
    gen_avg    = m.get("llamacpp:predicted_tokens_seconds")
    prompt_avg = m.get("llamacpp:prompt_tokens_seconds")
    if gen_avg:
        _LLM_AVG["gen"] = gen_avg
    if prompt_avg:
        _LLM_AVG["prompt"] = prompt_avg

    draft    = m.get("llamacpp:spec_decode_num_draft_tokens_total", 0)
    accepted = m.get("llamacpp:spec_decode_num_accepted_tokens_total", 0)
    # prompt-cache counters only exist on newer llama.cpp builds — "—" if absent
    p_queries = m.get("llamacpp:prompt_cache_queries_total", 0)
    p_hits    = m.get("llamacpp:prompt_cache_hits_total", 0)
    return {
        "server":            name,
        "running":           True,
        "phase":             phase,
        "gen_tps":           gen_tps,
        "gen_tps_avg":       gen_avg or _LLM_AVG.get("gen"),
        "prompt_tps":        prompt_tps,
        "prompt_tps_avg":    prompt_avg or _LLM_AVG.get("prompt"),
        "tokens_predicted":  int(m.get("llamacpp:tokens_predicted_total", 0)),
        "prompt_tokens":     int(m.get("llamacpp:prompt_tokens_total", 0)),
        "requests_processing": int(m.get("llamacpp:requests_processing", 0)),
        "requests_deferred":   int(m.get("llamacpp:requests_deferred", 0)),
        "draft_accept":      (accepted / draft) if draft > 0 else None,
        "draft_tokens":      int(draft),
        "cache_hit":         (p_hits / p_queries) if p_queries > 0 else None,
    }


# ── Steam streaming control ───────────────────────────────────────────────────
# The container is unprivileged, so up/down *actions* are queued as spool files
# that a host-side systemd .path unit picks up and executes (see host/ in repo
# root).  Status, however, needs no privileges at all: docker-compose already
# uses pid: host so psutil sees the host's compositor / steam processes.

_STREAM_GRAPHICAL_PROCS = ("cosmic-session", "cosmic-comp")
_STREAM_STEAM_PROCS     = ("steam",)

# Closed set of spool-file action tokens. The host handler only ever matches
# one of these against a fixed case statement, so a request file's contents
# can never be interpreted as shell input. "up" = Steam at the Deck's 1680x1050,
# "up-1440p" = Steam at 2560x1440, "down" = end the session.
_STREAM_ACTIONS = ("up", "up-1440p", "down")

def _proc_running(names: tuple[str, ...]) -> bool:
    for p in psutil.process_iter(["name"]):
        try:
            if p.info["name"] in names:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False

def get_stream_status() -> dict:
    """Headless / ready (graphical, no steam) / streaming (steam up)."""
    if not STREAM_SPOOL_DIR:
        return {"error": "STREAM_SPOOL_DIR not configured"}
    try:
        if _proc_running(_STREAM_STEAM_PROCS):
            state = "streaming"
        elif _proc_running(_STREAM_GRAPHICAL_PROCS):
            state = "ready"
        else:
            state = "headless"
    except Exception as exc:
        _log.warning("Stream status failed (%s)", type(exc).__name__)
        return {"error": "stream status unavailable"}
    return {"state": state}

def request_stream(action: str) -> tuple[bool, str]:
    """Queue a stream action ('up'/'up-1440p'/'down') by dropping a spool file."""
    if action not in _STREAM_ACTIONS:
        return False, "invalid action"
    if not STREAM_SPOOL_DIR:
        return False, "STREAM_SPOOL_DIR not configured"
    try:
        os.makedirs(STREAM_SPOOL_DIR, exist_ok=True)
        uid = f"{os.getpid()}.{threading.get_ident()}"
        tmp  = os.path.join(STREAM_SPOOL_DIR, f".{action}.{uid}.tmp")
        with open(tmp, "w") as f:
            f.write(action)
        # atomic publish so the .path glob never sees a half-written file
        os.replace(tmp, os.path.join(STREAM_SPOOL_DIR, f"{action}.{uid}.request"))
    except Exception as exc:
        _log.warning("Stream queue failed (%s)", type(exc).__name__)
        return False, "cannot queue stream request"
    return True, "queued"


# ── Desktop control (Wake-on-LAN + power off) ─────────────────────────────────
# Wake + power off: write a closed-set token to the spool dir; the host-side
# systemd unit (host/desktop-power-handler.sh) broadcasts the WoL magic packet
# from the server's LAN interface / ssh'es to the desktop for poweroff. (The
# container sits on a docker bridge where the kernel drops directed broadcasts
# — bc_forwarding=0 — so a packet sent from here never reaches the LAN.)
# The container never gets a shell or an SSH key.
# Status: cached TCP probe to :22 (sshd) — ECONNREFUSED still counts as UP
# (the kernel answered with a RST); only timeout/unreachable means OFF.

_DESKTOP_WAKE_MIN_GAP_S  = 10
_DESKTOP_POWER_MIN_GAP_S = 30
_DESKTOP_PROBE_INTERVAL  = 15
_desktop_lock  = threading.Lock()
_last_wake_ts  = 0.0
_last_power_ts = 0.0
_desktop_state: dict = {"up": None, "since": None, "checked": None}


def _desktop_log(line: str) -> None:
    msg = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} [desktop] {line}"
    print(msg, flush=True)  # shows in docker logs


def wake_desktop() -> tuple[bool, str]:
    """Queue a wake request (host-side handler broadcasts the magic packet)."""
    global _last_wake_ts
    if WOL_MAC_ERROR:
        return False, WOL_MAC_ERROR
    if not WOL_DESKTOP_MAC:
        return False, "WOL_DESKTOP_MAC not configured"
    if not DESKTOP_SPOOL_DIR:
        return False, "DESKTOP_SPOOL_DIR not configured"
    with _desktop_lock:
        now  = time.monotonic()
        wait = _DESKTOP_WAKE_MIN_GAP_S - (now - _last_wake_ts)
        if wait > 0:
            return False, f"rate limited — retry in {int(wait) + 1}s"
        _last_wake_ts = now
    try:
        os.makedirs(DESKTOP_SPOOL_DIR, exist_ok=True)
        uid = f"{os.getpid()}.{threading.get_ident()}"
        tmp = os.path.join(DESKTOP_SPOOL_DIR, f".wake.{uid}.tmp")
        with open(tmp, "w") as f:
            f.write("wake")
        # atomic publish so the .path glob never sees a half-written file
        os.replace(tmp, os.path.join(DESKTOP_SPOOL_DIR, f"wake.{uid}.request"))
    except OSError as exc:
        with _desktop_lock:
            _last_wake_ts = 0.0   # write failed → allow an immediate retry
        _desktop_log(f"wake FAILED ({type(exc).__name__})")
        return False, "cannot queue wake request"
    _desktop_log("wake queued → host handler broadcasts the magic packet")
    return True, "queued — host handler sends the magic packet"


def poweroff_desktop() -> tuple[bool, str]:
    """Queue a poweroff request for the desktop (host-side ssh handler)."""
    global _last_power_ts
    if not DESKTOP_SPOOL_DIR:
        return False, "DESKTOP_SPOOL_DIR not configured"
    with _desktop_lock:
        now  = time.monotonic()
        wait = _DESKTOP_POWER_MIN_GAP_S - (now - _last_power_ts)
        if wait > 0:
            return False, f"rate limited — retry in {int(wait) + 1}s"
        _last_power_ts = now
    try:
        os.makedirs(DESKTOP_SPOOL_DIR, exist_ok=True)
        uid = f"{os.getpid()}.{threading.get_ident()}"
        tmp = os.path.join(DESKTOP_SPOOL_DIR, f".poweroff.{uid}.tmp")
        with open(tmp, "w") as f:
            f.write("poweroff")
        # atomic publish so the .path glob never sees a half-written file
        os.replace(tmp, os.path.join(DESKTOP_SPOOL_DIR, f"poweroff.{uid}.request"))
    except OSError as exc:
        with _desktop_lock:
            _last_power_ts = 0.0   # write failed → allow an immediate retry
        _desktop_log(f"poweroff FAILED ({type(exc).__name__})")
        return False, "cannot queue poweroff request"
    _desktop_log("poweroff queued")
    return True, "queued"


def get_desktop_status() -> dict:
    """Cached up/down state of the desktop (background TCP probe to :22)."""
    if not WOL_DESKTOP_IP:
        return {"error": "WOL_DESKTOP_IP not configured"}
    with _desktop_lock:
        return dict(_desktop_state)


def _desktop_probe_loop() -> None:
    while True:
        try:
            with socket.create_connection((WOL_DESKTOP_IP, 22), timeout=2):
                up = True
        except ConnectionRefusedError:
            up = True   # kernel sent a RST — host is up, only sshd is closed
        except OSError:
            up = False
        now = time.time()
        with _desktop_lock:
            if _desktop_state["up"] != up:
                _desktop_state["since"] = now
            _desktop_state["up"] = up
            _desktop_state["checked"] = now
        time.sleep(_DESKTOP_PROBE_INTERVAL)


def start_desktop_monitor() -> None:
    """Daemon thread probing the desktop's reachability (only if configured)."""
    if not WOL_DESKTOP_IP:
        return
    threading.Thread(target=_desktop_probe_loop, daemon=True).start()


# ── Feature flags ──────────────────────────────────────────────────────────────

def _security_report_dir() -> str | None:
    """Return the configured report directory without checking its existence."""
    value = SECURITY_REPORT_DIR
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def get_security_report() -> dict:
    """Read the fixed latest.json via security_report; SECURITY_REPORT_DIR gates the feature."""
    return security_report.read_report(_security_report_dir())


def _health_report_dir() -> str | None:
    """Return the configured report directory without checking its existence."""
    value = HEALTH_REPORT_DIR
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def get_health_report() -> dict:
    """Read the fixed latest.json via health_report; HEALTH_REPORT_DIR gates the feature."""
    return health_report.read_report(_health_report_dir())


def get_features() -> dict:
    """Return which optional integrations are configured via .env."""
    return {
        "shelly":  bool(SHELLY_PLUG_URL),
        "shelly2": bool(SHELLY_PLUG_2_URL),
        "adguard": bool(ADGUARD_URL),
        "ollama":  bool(OLLAMA_URL),
        "llama":   bool(LLAMA_SERVER_URL or LLAMA_BOLT_URL or LLAMA_COMPANION_URL
                         or RADIANCE_GLIMMER_URL
                         or RADIANCE_QWEN4_URL or PYROCLAST_QWEN4_URL
                         or PYROCLAST_NANO_URL or STRATA_NANO_URL),
        "stream":  bool(STREAM_SPOOL_DIR),
        "security": _security_report_dir() is not None,
        "health": _health_report_dir() is not None,
        "wake":           bool(WOL_DESKTOP_MAC) and bool(DESKTOP_SPOOL_DIR),
        "desktop_power":  bool(DESKTOP_SPOOL_DIR),
        "desktop_status": bool(WOL_DESKTOP_IP),
        "opencode_go":    _read_opencode_go_key() is not None,
        "ai_services":    bool(_litellm_config_path()) or _read_opencode_go_key() is not None,
    }
