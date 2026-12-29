#!/usr/bin/env python3
"""Generic Persona outage/disconnection diagnostics and safe Hub recovery helpers.

Stdlib-only module designed for both:
- Native Tornado routes in server.py (/api/persona/diagnose, /api/persona/hub-action)
- Zero-restart fallback via tools.py (actions: persona_diagnose, persona_hub_action)

All host-specific wiring is supplied via environment variables or ./.env:
  WEBCLI_PERSONA_HOME           Home directory containing .persona/ (default: WEBCLI_HOME / ~)
  WEBCLI_PERSONA_HUB_URL        Optional explicit Hub HTTP base URL
  WEBCLI_PERSONA_HUB_DIR        Optional shared Hub directory with logs/ and .instance.lock
  WEBCLI_PERSONA_PG_DIR         Optional PostgreSQL data directory with postgres.log
  WEBCLI_PERSONA_HUB_CMD        Optional adapter CLI supporting `status` and `restart-pod [--pod NAME]`
  WEBCLI_PERSONA_RECONNECT_CMD  Optional reconnect CLI (defaults to <persona_home>/bin/persona-node-reconnect)
"""
from datetime import datetime, timezone
import fcntl
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ENV_FILE = os.path.join(HERE, ".env")
POD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,127}$")
HUB_POD_RE = re.compile(r"^([a-z0-9][a-z0-9-]*)-[a-z0-9]{5,10}-[a-z0-9]{4,6}$")
ISO_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))")
LOG_TS_RE = re.compile(r"(\d{4}[/-]\d{2}[/-]\d{2}[ T]\d{2}:\d{2}:\d{2})")
CONFIG_KEYS = (
    "WEBCLI_ROOT",
    "WEBCLI_HOME",
    "WEBCLI_PERSONA_HOME",
    "WEBCLI_PERSONA_HUB_URL",
    "WEBCLI_PERSONA_HUB_DIR",
    "WEBCLI_PERSONA_PG_DIR",
    "WEBCLI_PERSONA_HUB_CMD",
    "WEBCLI_PERSONA_RECONNECT_CMD",
)
HUB_ONLY_KEYS = frozenset({
    "WEBCLI_PERSONA_HUB_URL",
    "WEBCLI_PERSONA_HUB_DIR",
    "WEBCLI_PERSONA_PG_DIR",
    "WEBCLI_PERSONA_HUB_CMD",
    "WEBCLI_PERSONA_RECONNECT_CMD",
})


class PersonaDiagError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _read_dotenv(path=DEFAULT_ENV_FILE):
    """Parse simple KEY=VALUE lines from .env without executing shell code."""
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return values
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
            if "=" not in line:
                continue
        key, rhs = line.split("=", 1)
        key = key.strip()
        rhs = rhs.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if not rhs:
            values[key] = ""
            continue
        if rhs[0] in ("'", '"'):
            try:
                parsed = shlex.split(rhs)
                values[key] = parsed[0] if parsed else ""
            except ValueError:
                continue
        else:
            rhs = re.sub(r"\s+#.*$", "", rhs).strip()
            values[key] = rhs
    return values


def _norm_path(path):
    return os.path.realpath(os.path.expanduser(path)) if path else ""


def load_config(env_file=None, *, persona_home=None, hub_url=None, root=None):
    """Load Persona diagnostic configuration with strict test-override isolation."""
    dotenv = _read_dotenv(env_file or DEFAULT_ENV_FILE)

    env_phome = (os.environ.get("WEBCLI_PERSONA_HOME") or "").strip()
    dotenv_phome = (dotenv.get("WEBCLI_PERSONA_HOME") or "").strip()
    explicit_phome = (persona_home or env_phome).strip()

    # Keep tests and explicit overrides completely isolated from ./.env Hub wiring.
    isolated = False
    if explicit_phome and dotenv_phome:
        isolated = _norm_path(explicit_phome) != _norm_path(dotenv_phome)
    elif explicit_phome and not dotenv_phome:
        # Explicit override when .env has no WEBCLI_PERSONA_HOME should still ignore Hub entries.
        isolated = any((dotenv.get(k) or "").strip() for k in HUB_ONLY_KEYS)

    def pick(key, explicit=None):
        if explicit is not None and str(explicit).strip() != "":
            return str(explicit).strip()
        env_val = (os.environ.get(key) or "").strip()
        if env_val:
            return env_val
        if isolated and key in HUB_ONLY_KEYS:
            return ""
        return (dotenv.get(key) or "").strip()

    resolved_root = pick("WEBCLI_ROOT", root) or os.path.expanduser("~")
    resolved_home = (
        explicit_phome
        or dotenv_phome
        or (os.environ.get("WEBCLI_HOME") or "").strip()
        or (dotenv.get("WEBCLI_HOME") or "").strip()
        or os.path.expanduser("~")
    )
    resolved_hub_url = pick("WEBCLI_PERSONA_HUB_URL", hub_url).rstrip("/")
    resolved_hub_dir = pick("WEBCLI_PERSONA_HUB_DIR")
    if not resolved_hub_dir and not isolated:
        cand = os.path.join(resolved_root, "persona-hub")
        if os.path.isdir(cand):
            resolved_hub_dir = cand
    resolved_pg_dir = pick("WEBCLI_PERSONA_PG_DIR")
    if not resolved_pg_dir and resolved_hub_dir and not isolated:
        cand = os.path.join(os.path.dirname(os.path.abspath(resolved_hub_dir)), "persona-pg")
        if os.path.isdir(cand):
            resolved_pg_dir = cand
    resolved_hub_cmd = pick("WEBCLI_PERSONA_HUB_CMD")
    resolved_reconnect_cmd = pick("WEBCLI_PERSONA_RECONNECT_CMD")
    if not resolved_reconnect_cmd and not isolated:
        cand = os.path.join(resolved_home, "bin", "persona-node-reconnect")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            resolved_reconnect_cmd = cand

    return {
        "root": resolved_root,
        "persona_home": resolved_home,
        "hub_url": resolved_hub_url,
        "hub_dir": resolved_hub_dir,
        "pg_dir": resolved_pg_dir,
        "hub_cmd": resolved_hub_cmd,
        "reconnect_cmd": resolved_reconnect_cmd,
        "isolated": isolated,
    }


def make_redactor(persona_home):
    """Strip ANSI/control chars and redact known local credentials from diagnostic text."""
    config = os.path.join(persona_home, ".persona")
    secrets = []
    for path, field in (
        (os.path.join(config, "link.json"), ("token",)),
        (os.path.join(config, "launch.key"), ()),
        (os.path.join(config, "claude-settings.json"), ("env", "ANTHROPIC_AUTH_TOKEN")),
        (os.path.join(persona_home, ".claude", "settings.json"), ("env", "ANTHROPIC_AUTH_TOKEN")),
    ):
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
            value = json.loads(raw) if field else raw.strip()
            for key in field:
                value = value.get(key) if isinstance(value, dict) else None
            if isinstance(value, str) and value:
                secrets.extend((value, urllib.parse.quote(value, safe="")))
        except (OSError, ValueError):
            pass
    values = sorted(set(secrets), key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(s) for s in values)) if values else None

    def redact(text):
        text = str(text or "")
        text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]", "", text)
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]", "", text)
        if pattern:
            text = pattern.sub("[已隐藏]", text)
        text = re.sub(
            r"(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
            "[已隐藏]",
            text,
        )
        text = re.sub(
            r"(?im)(\b[\w-]*(?:token|api[_-]?key|launch[_-]?key|secret|password)[\w-]*[\"']?[ \t]*[:=][ \t]*)"
            r"(?:[\"'][^\"'\n]*[\"']|[^\s,;]+)",
            r"\1[已隐藏]",
            text,
        )
        return re.sub(
            r"(?i)\b(bearer\s+|authorization[\"']?\s*:\s*basic\s+)\S+|"
            r"(?:\b(?:sk-|ghp_|gho_|github_pat_|xox[bpars]-)[\w-]{10,})|"
            r"(?<=://)[^/\s]+:[^/\s]+(?=@)",
            lambda m: (m[1] or "") + "[已隐藏]",
            text,
        )

    return redact


def _parse_iso_ts(raw):
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _parse_line_ts(line):
    m = ISO_TS_RE.search(line)
    if m:
        return m.group(1)
    m = LOG_TS_RE.search(line)
    if m:
        return m.group(1).replace("/", "-")
    return ""


def _clip(text, limit=220):
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _tail_lines(path, max_lines=15, max_bytes=32768):
    try:
        st = os.stat(path)
        size = st.st_size
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            chunk = f.read()
        text = chunk.decode("utf-8", "replace")
        lines = text.splitlines()
        if size > max_bytes and lines:
            lines = lines[1:]  # drop partial leading line
        return lines[-max_lines:], st.st_mtime
    except OSError:
        return [], None


def _find_local_pids():
    """Find live local persona-node (daemon mode) and persona-link (run mode) PIDs."""
    node_pids = []
    link_pids = []
    my_pid = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return {"node_pids": node_pids, "link_pids": link_pids}
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
                stat_raw = f.read()
            rparen = stat_raw.rfind(")")
            if rparen >= 0:
                state = stat_raw[rparen + 2 : rparen + 3]
                if state == "Z":
                    continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
            if not raw:
                continue
            parts = [p.decode("utf-8", "replace") for p in raw.split(b"\x00") if p]
            if not parts:
                continue
            exe = os.path.basename(parts[0])
            if exe == "persona-node" and len(parts) >= 2 and parts[1] == "node":
                node_pids.append(pid)
            elif exe == "persona-link" and len(parts) >= 2 and parts[1] == "run":
                link_pids.append(pid)
        except OSError:
            continue
    return {"node_pids": sorted(node_pids), "link_pids": sorted(link_pids)}


def _inspect_local(cfg, redact):
    pdir = os.path.join(cfg["persona_home"], ".persona")
    procs = _find_local_pids()
    now = time.time()

    status_raw = {}
    status_err = ""
    try:
        with open(os.path.join(pdir, "link.status.json"), encoding="utf-8") as f:
            parsed = json.load(f)
        if isinstance(parsed, dict):
            status_raw = parsed
        else:
            status_err = "link.status.json 格式无效"
    except (OSError, ValueError):
        status_err = "无法读取 Persona Link 状态"

    def pick_str(key):
        v = status_raw.get(key)
        return redact(v) if isinstance(v, str) else ""

    last_seen = pick_str("last_seen")
    last_seen_ts = _parse_iso_ts(last_seen)
    last_seen_age = int(max(0, now - last_seen_ts)) if last_seen_ts is not None else None
    attention = status_raw.get("attention") if isinstance(status_raw.get("attention"), dict) else {}
    addrs = [redact(a) for a in (status_raw.get("addrs") or []) if isinstance(a, str)][:4]

    link_status = {
        "error": status_err,
        "state": pick_str("state"),
        "mode": pick_str("mode"),
        "hub_name": pick_str("hub_name"),
        "machine": pick_str("machine"),
        "machine_name": pick_str("machine_name"),
        "node": pick_str("node"),
        "listen": pick_str("listen"),
        "addrs": addrs,
        "from": pick_str("from"),
        "address": pick_str("address"),
        "last_seen": last_seen,
        "last_seen_age_sec": last_seen_age,
        "updated": pick_str("updated"),
        "version": pick_str("version"),
        "pid": status_raw.get("pid") if isinstance(status_raw.get("pid"), int) else None,
        "needs_you": attention.get("needs_you") if isinstance(attention.get("needs_you"), int) else 0,
    }

    connector_address = ""
    try:
        with open(os.path.join(pdir, "connector-address"), encoding="utf-8") as f:
            connector_address = redact(f.read().strip())
    except OSError:
        pass

    link_lines, link_mtime = _tail_lines(os.path.join(pdir, "link.log"), max_lines=40, max_bytes=32768)
    last_stream_ended = ""
    last_stream_started = ""
    last_paired = ""
    for line in link_lines:
        clean = _clip(redact(line))
        if "stream " in clean and " ended" in clean:
            last_stream_ended = clean
        elif "passive: stream from " in clean:
            last_stream_started = clean
        elif "paired with hub" in clean:
            last_paired = clean

    node_lines, node_mtime = _tail_lines(os.path.join(pdir, "node-attach.log"), max_lines=80, max_bytes=65536)
    node_alerts = []
    send_error_count = 0
    for line in node_lines:
        clean = _clip(redact(line))
        if "send_error" in clean:
            send_error_count += 1
        if re.search(r"connection_lost|send_error|level=(?:WARN|ERROR)|session list", clean):
            node_alerts.append(clean)

    reconnect_lines, _ = _tail_lines(os.path.join(pdir, "reconnect.log"), max_lines=5, max_bytes=16384)
    reconnect_tail = [_clip(redact(line)) for line in reconnect_lines if line.strip()]

    return {
        "node_pids": procs["node_pids"],
        "link_pids": procs["link_pids"],
        "node_running": bool(procs["node_pids"]),
        "link_running": bool(procs["link_pids"]),
        "link_status": link_status,
        "connector_address": connector_address,
        "link_log": {
            "tail": [_clip(redact(line)) for line in link_lines[-6:] if line.strip()],
            "last_stream_ended": last_stream_ended,
            "last_stream_started": last_stream_started,
            "last_paired": last_paired,
            "age_sec": int(max(0, now - link_mtime)) if link_mtime else None,
        },
        "node_log": {
            "alerts": node_alerts[-6:],
            "send_error_count": send_error_count,
            "age_sec": int(max(0, now - node_mtime)) if node_mtime else None,
        },
        "reconnect_tail": reconnect_tail,
    }


def _hub_port(cfg):
    if cfg["hub_dir"]:
        try:
            with open(os.path.join(cfg["hub_dir"], "home", ".persona", "hub.json"), encoding="utf-8") as f:
                listen = str(json.load(f).get("listen") or "")
            m = re.search(r":(\d+)$", listen.strip())
            if m:
                return int(m.group(1))
        except (OSError, ValueError, TypeError):
            pass
    return 18660


def _resolve_hub_target(cfg, link_status):
    if cfg["hub_url"]:
        try:
            parsed = urllib.parse.urlsplit(cfg["hub_url"])
            if parsed.scheme in ("http", "https") and parsed.hostname:
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                return {"url": cfg["hub_url"], "host": parsed.hostname, "port": port, "source": "config"}
        except ValueError:
            pass

    port = _hub_port(cfg)
    hub_name = (link_status.get("hub_name") or "").strip()
    m = HUB_POD_RE.match(hub_name)
    if m:
        try:
            with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace", encoding="utf-8") as f:
                ns = f.read().strip()
        except OSError:
            ns = ""
        if ns:
            svc_host = f"{m.group(1)}.{ns}.svc.cluster.local"
            return {"url": f"http://{svc_host}:{port}", "host": svc_host, "port": port, "source": "cluster_dns"}

    for key in ("address", "from"):
        addr = (link_status.get(key) or "").strip()
        if not addr:
            continue
        try:
            ip = ipaddress.ip_address(addr)
            host_fmt = f"[{ip}]" if ip.version == 6 else str(ip)
            return {"url": f"http://{host_fmt}:{port}", "host": str(ip), "port": port, "source": key}
        except ValueError:
            if re.fullmatch(r"[A-Za-z0-9.-]{1,253}", addr) and "." in addr:
                return {"url": f"http://{addr}:{port}", "host": addr, "port": port, "source": key}
    return None


def _categorize_net_error(exc):
    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, OSError) and exc.errno == 111:
        return "connection_refused"
    return type(exc).__name__


def _inspect_hub(cfg, target, redact):
    now = time.time()
    result = {
        "target": target,
        "dns_ok": None,
        "resolved_ips": [],
        "dns_error": "",
        "tcp_ok": None,
        "tcp_latency_ms": None,
        "tcp_error": "",
        "ssh_tcp_ok": None,
        "http_ok": None,
        "http_status": None,
        "http_version": "",
        "http_hub_name": "",
        "http_error": "",
        "shared_logs": None,
    }

    if target:
        host, port, url = target["host"], target["port"], target["url"]
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            result["dns_ok"] = True
            result["resolved_ips"] = sorted(set(i[4][0] for i in infos))[:4]
        except OSError as exc:
            result["dns_ok"] = False
            result["dns_error"] = redact(str(exc))

        if result["dns_ok"]:
            t0 = time.monotonic()
            try:
                with socket.create_connection((host, port), timeout=2.0):
                    result["tcp_ok"] = True
                    result["tcp_latency_ms"] = int((time.monotonic() - t0) * 1000)
            except OSError as exc:
                result["tcp_ok"] = False
                result["tcp_error"] = _categorize_net_error(exc)

            if cfg["hub_dir"] or host.endswith(".svc.cluster.local"):
                try:
                    with socket.create_connection((host, 2222), timeout=1.0):
                        result["ssh_tcp_ok"] = True
                except OSError:
                    result["ssh_tcp_ok"] = False

            if result["tcp_ok"]:
                health_url = url.rstrip("/") + "/api/v1/health"
                try:
                    req = urllib.request.Request(health_url, headers={"Accept": "application/json"})
                    with urllib.request.urlopen(req, timeout=2.5) as resp:
                        result["http_status"] = resp.status
                        body = json.loads(resp.read(8192).decode("utf-8", "replace"))
                        if resp.status == 200 and isinstance(body, dict) and body.get("ok"):
                            result["http_ok"] = True
                            result["http_version"] = redact(body.get("version") or "")
                            result["http_hub_name"] = redact(body.get("hub_name") or "")
                        else:
                            result["http_ok"] = False
                            result["http_error"] = f"HTTP {resp.status}"
                except urllib.error.HTTPError as exc:
                    result["http_ok"] = False
                    result["http_status"] = exc.code
                    result["http_error"] = f"HTTP {exc.code}"
                except Exception as exc:
                    result["http_ok"] = False
                    result["http_error"] = _categorize_net_error(exc)

    if cfg["hub_dir"] and os.path.isdir(cfg["hub_dir"]):
        hdir = cfg["hub_dir"]
        lock_state = "unknown"
        lock_holder = ""
        lock_path = os.path.join(hdir, ".instance.lock")
        if os.path.exists(lock_path):
            try:
                with open(lock_path, "r+", encoding="utf-8", errors="replace") as f:
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        lock_state = "free"
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    except BlockingIOError:
                        lock_state = "held"
                    f.seek(0)
                    lock_holder = _clip(redact(f.read(256).strip()), 160)
            except OSError:
                lock_state = "unknown"

        boot_lines, boot_mtime = _tail_lines(os.path.join(hdir, "logs", "boot.log"), max_lines=8, max_bytes=16384)
        boot_tail = [_clip(redact(line)) for line in boot_lines if line.strip()]
        latest_boot_pod = ""
        latest_pg_check = ""
        latest_personad = ""
        for line in boot_tail:
            m = re.search(r"entry:\s+(\S+)\s+starting", line)
            if m:
                latest_boot_pod = m.group(1)
            if "postgres port check:" in line:
                latest_pg_check = line
            if "personad supervise starting" in line:
                latest_personad = line

        hub_lines, hub_mtime = _tail_lines(os.path.join(hdir, "logs", "hub.log"), max_lines=12, max_bytes=32768)
        hub_tail = [_clip(redact(line)) for line in hub_lines if line.strip()]
        channel_warnings = [
            line for line in hub_tail[-10:]
            if re.search(r"channels:.*(?:trying again|did not go out|没在运行)", line)
        ]

        pg_tail = []
        pg_mtime = None
        pg_fatal = []
        if cfg["pg_dir"] and os.path.isdir(cfg["pg_dir"]):
            pg_lines, pg_mtime = _tail_lines(os.path.join(cfg["pg_dir"], "postgres.log"), max_lines=6, max_bytes=16384)
            pg_tail = [_clip(redact(line)) for line in pg_lines if line.strip()]
            pg_fatal = [line for line in pg_tail if re.search(r"\b(?:FATAL|PANIC)\b", line)]

        result["shared_logs"] = {
            "lock_state": lock_state,
            "lock_holder": lock_holder,
            "boot_log_age_sec": int(max(0, now - boot_mtime)) if boot_mtime else None,
            "boot_tail": boot_tail,
            "latest_boot_pod": latest_boot_pod,
            "latest_pg_check": latest_pg_check,
            "latest_personad": latest_personad,
            "hub_log_age_sec": int(max(0, now - hub_mtime)) if hub_mtime else None,
            "hub_tail": hub_tail,
            "channel_warnings": channel_warnings[:4],
            "pg_log_age_sec": int(max(0, now - pg_mtime)) if pg_mtime else None,
            "pg_tail": pg_tail,
            "pg_fatal": pg_fatal[:3],
        }

    return result


def _inspect_cluster(cfg, redact):
    if not cfg["hub_cmd"]:
        return {"configured": False, "ok": None, "capabilities": {"restart_pod": False}}
    try:
        argv = shlex.split(cfg["hub_cmd"]) + ["status"]
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=12)
    except FileNotFoundError:
        return {
            "configured": True, "ok": False, "error": "未找到 Hub 控制脚本",
            "capabilities": {"restart_pod": False},
        }
    except subprocess.TimeoutExpired:
        return {
            "configured": True, "ok": False, "error": "查询集群状态超时",
            "capabilities": {"restart_pod": False},
        }
    except (OSError, ValueError):
        return {
            "configured": True, "ok": False, "error": "无法运行 Hub 控制脚本",
            "capabilities": {"restart_pod": False},
        }

    raw = (proc.stdout or proc.stderr or "").strip()
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return {
            "configured": True, "ok": False, "error": "Hub 控制脚本返回格式无效",
            "capabilities": {"restart_pod": False},
        }

    if not data.get("ok"):
        return {
            "configured": True, "ok": False,
            "error": _clip(redact(data.get("error") or "集群状态查询失败"), 200),
            "capabilities": {"restart_pod": False},
        }

    svc_raw = data.get("service") if isinstance(data.get("service"), dict) else {}
    service = {
        "name": redact(svc_raw.get("name") or ""),
        "status": redact(svc_raw.get("status") or ""),
        "status_msg": _clip(redact(svc_raw.get("status_msg") or ""), 240),
        "is_online": bool(svc_raw.get("is_online")) if "is_online" in svc_raw else None,
        "replicas": int(svc_raw.get("replicas") or 0),
        "ready_replicas": int(svc_raw.get("ready_replicas") or 0),
        "resource_pool": redact(svc_raw.get("resource_pool") or ""),
        "restart_count": int(svc_raw.get("restart_count") or 0),
    }

    pods = []
    for p in (data.get("pods") or [])[:5]:
        if not isinstance(p, dict):
            continue
        pods.append({
            "name": redact(p.get("name") or ""),
            "status": redact(p.get("status") or ""),
            "status_msg": _clip(redact(p.get("status_msg") or ""), 240),
            "node": redact(p.get("node") or ""),
            "create_time": redact(p.get("create_time") or ""),
            "update_time": redact(p.get("update_time") or ""),
            "restart_count": int(p.get("restart_count") or 0),
        })

    events = []
    for e in (data.get("events") or [])[:20]:
        if not isinstance(e, dict):
            continue
        events.append({
            "time": redact(e.get("time") or ""),
            "type": redact(e.get("type") or ""),
            "reason": redact(e.get("reason") or ""),
            "pod": redact(e.get("pod") or ""),
            "reporter": redact(e.get("reporter") or ""),
            "count": int(e.get("count") or 1),
            "message": _clip(redact(e.get("message") or ""), 450),
        })

    caps_raw = data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {}
    return {
        "configured": True,
        "ok": True,
        "provider": redact(data.get("provider") or "cluster"),
        "service": service,
        "pods": pods,
        "events": events,
        "capabilities": {"restart_pod": bool(caps_raw.get("restart_pod"))},
    }


def _fmt_age(sec):
    if sec is None:
        return ""
    if sec < 60:
        return f"{sec}s 前"
    if sec < 3600:
        return f"{sec // 60}m 前"
    return f"{sec // 3600}h{(sec % 3600) // 60}m 前"


def _synthesize(local, hub, cluster, cfg):
    ls = local["link_status"]
    link_state = ls.get("state") or ""
    local_ok = local["node_running"] and local["link_running"]
    shared = hub.get("shared_logs") or {}
    pods = cluster.get("pods") or [] if cluster.get("ok") else []
    service = cluster.get("service") or {} if cluster.get("ok") else {}
    events = cluster.get("events") or [] if cluster.get("ok") else []
    cur_pod = pods[0] if pods else None
    cur_pod_name = (cur_pod or {}).get("name") or ""
    cur_pod_node = (cur_pod or {}).get("node") or ""
    cur_pod_status = (cur_pod or {}).get("status") or ""

    cur_events = [e for e in events if not cur_pod_name or not e.get("pod") or e.get("pod") == cur_pod_name]
    mount_events = [
        e for e in cur_events
        if e.get("reason") == "FailedMount"
        or re.search(r"FailedMount|MountVolume|mmlscluster|csi\.sock", e.get("message") or "", re.I)
    ]
    sched_events = [
        e for e in cur_events
        if e.get("reason") == "FailedScheduling"
        or re.search(r"TeamQuotaNotEnough|Insufficient|quota", e.get("message") or "", re.I)
    ]
    crash_statuses = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "OOMKilled", "Error", "Failed"}

    warnings = []
    for cw in shared.get("channel_warnings") or []:
        warnings.append(cw)
    if local["node_log"]["send_error_count"] > 0 and hub.get("http_ok"):
        warnings.append(f"node-attach.log 尾部存在 {local['node_log']['send_error_count']} 条历史 send_error")

    code = "unknown"
    level = "warn"
    title = "Persona 状态未知"
    detail = "无法确定当前故障层，请展开时间线与日志查看详情。"
    suggestion = "点击「刷新」重试，或复制失联报告给维护人员。"

    if hub.get("http_ok"):
        if not local_ok:
            code = "local_node_down"
            level = "error"
            missing = []
            if not local["node_running"]:
                missing.append("persona-node")
            if not local["link_running"]:
                missing.append("persona-link")
            title = "本机 Persona 进程未运行"
            detail = f"Hub 服务正常响应，但本机缺少运行中的 {'、'.join(missing)} 进程。"
            suggestion = "请在本机启动或检查 persona-node-start 服务进程。"
        elif link_state != "connected":
            code = "link_disconnected"
            level = "warn"
            title = "Hub 在线，但本机 Link 未连接"
            detail = f"Hub HTTP 健康检查通过，但本机 Persona Link 当前状态为「{link_state or '未知'}」。"
            if local["link_log"]["last_stream_ended"]:
                detail += f" 最近断连：{local['link_log']['last_stream_ended']}"
            suggestion = "尝试执行「重新配对 Link」或等待主动重连。"
        else:
            code = "healthy"
            level = "ok"
            title = "Persona 链路健康"
            ver = f" v{hub['http_version']}" if hub.get("http_version") else ""
            node_info = f"（节点 {cur_pod_node}）" if cur_pod_node else ""
            detail = f"本机进程在线、Link 已连接，Hub{ver} 健康检查通过{node_info}。"
            suggestion = "如个别消息通道仍未恢复，请展开下方非致命提醒查看。"
    else:
        has_target = hub.get("target") is not None
        if not has_target and not local_ok:
            code = "local_node_down"
            level = "error"
            title = "本机 Persona 进程未运行"
            detail = "未检测到运行中的 persona-node / persona-link 进程，且未配置可探测的 Hub 地址。"
            suggestion = "请先启动本机 Persona 节点进程。"
        elif cluster.get("ok") and cur_pod and mount_events and cur_pod_status != "Running":
            code = "hub_pod_mount_failed"
            level = "error"
            ev = mount_events[0]
            hint = ""
            if re.search(r"mmlscluster|gpfs|csi\.sock", ev.get("message") or "", re.I):
                hint = "（共享存储/GPFS 客户端或 CSI 异常超时）"
            title = "Hub Pod 卡在卷挂载失败"
            detail = (
                f"本机节点{'正常' if local_ok else '也未完整运行'}；"
                f"Hub Pod {cur_pod_name} 在节点 {cur_pod_node or '未知'} 上处于 {cur_pod_status}"
                f"{hint}，反复触发 FailedMount，导致主容器无法启动。"
            )
            suggestion = "点击「重启 Hub Pod」让集群将 Pod 重新调度到其他健康节点（不删除服务、不改变外部地址）。"
        elif cluster.get("ok") and (
            (cur_pod and cur_pod_status == "Pending") or (cur_pod and cur_pod_status != "Running" and sched_events)
        ):
            code = "hub_pod_quota_pending"
            level = "error"
            msg = sched_events[0]["message"] if sched_events else ((cur_pod or {}).get("status_msg") or "资源调度等待中")
            title = "Hub Pod 排队/配额不足"
            detail = f"Hub Pod {cur_pod_name or '新实例'} 暂时无法调度运行：{msg}"
            suggestion = "等待资源池释放配额或联系集群管理员扩容；重启 Pod 仅会重新排队。"
        elif cluster.get("ok") and cur_pod and cur_pod_status in crash_statuses:
            code = "hub_pod_crashloop"
            level = "error"
            title = f"Hub Pod 状态异常（{cur_pod_status}）"
            detail = f"Hub Pod {cur_pod_name}（节点 {cur_pod_node or '未知'}）处于 {cur_pod_status}：{cur_pod.get('status_msg') or '请查看事件详情'}。"
            suggestion = "可尝试「重启 Hub Pod」并查看启动日志与集群事件。"
        elif cluster.get("ok") and (service.get("is_online") is False or service.get("replicas") == 0 or not pods):
            code = "hub_service_offline"
            level = "error"
            title = "Hub 服务未上线"
            detail = f"集群中 Persona Hub 服务当前离线或无活跃 Pod（{service.get('status_msg') or service.get('status') or '0 副本'}）。"
            suggestion = "请在集群控制台将服务重新上线。"
        elif cluster.get("ok") and cur_pod and (
            cur_pod_status == "Running"
            or (
                shared.get("boot_log_age_sec") is not None
                and shared["boot_log_age_sec"] < 120
                and not shared.get("latest_personad")
            )
            or (
                cur_pod_status in ("Initializing", "ContainerNotReady")
                and not mount_events
                and (cur_pod.get("create_time") and (time.time() - (_parse_iso_ts(cur_pod["create_time"]) or 0)) < 120)
            )
        ):
            code = "hub_pod_starting"
            level = "warn"
            title = "Hub Pod 正在启动中"
            detail = f"Pod {cur_pod_name} 已调度到 {cur_pod_node or '节点'}（{cur_pod_status}），正在执行启动脚本与数据库恢复，服务端口暂未就绪。"
            suggestion = "请等待 30–60 秒后点击「重试连接」。"
        elif hub.get("ssh_tcp_ok") is True or (shared.get("lock_state") == "held" and hub.get("tcp_ok") is False):
            code = "hub_process_down"
            level = "error"
            title = "Hub Pod 存活但服务进程未响应"
            detail = "Hub Pod 仍持有实例锁或 SSH 端口可达，但主服务端口拒绝连接/无响应。"
            suggestion = "可查看 hub.log / postgres.log，或尝试「重启 Hub Pod」恢复。"
        elif has_target and hub.get("tcp_ok") is False:
            code = "hub_unreachable"
            level = "error"
            err_kind = hub.get("tcp_error") or hub.get("dns_error") or "unreachable"
            err_map = {
                "connection_refused": "端口拒绝连接（无就绪后端）",
                "timeout": "连接超时",
            }
            reason = err_map.get(err_kind, f"网络错误（{err_kind}）")
            last_hub = _fmt_age(shared.get("hub_log_age_sec"))
            extra = f"，hub.log 最后写入于 {last_hub}" if last_hub else ""
            title = "本机正常，但 Hub 不可达" if local_ok else "Persona Hub 不可达"
            detail = f"探测 Hub {hub['target']['host']}:{hub['target']['port']} 失败：{reason}{extra}。"
            if not cluster.get("configured"):
                suggestion = "未配置集群查询脚本；请检查 Hub Pod 状态或通过 SSH 排查共享日志。"
            elif not cluster.get("ok"):
                suggestion = f"集群状态查询也失败（{cluster.get('error') or '未知错误'}），请稍后重试或复制报告排查。"
            else:
                suggestion = "可查看下方集群事件与日志，或尝试「重启 Hub Pod」重新调度。"
        elif not local_ok:
            code = "local_node_down"
            level = "error"
            title = "本机 Persona 进程未运行"
            detail = "未检测到完整的 persona-node / persona-link 进程。"
            suggestion = "请检查本机 persona-node-start 运行状态。"
        elif link_state and link_state != "connected":
            code = "link_disconnected"
            level = "warn"
            title = "Persona Link 未连接"
            detail = f"本机 Link 状态为「{link_state}」，未与 Hub 建立活动连接。"
            suggestion = "检查 Hub 可达性或点击「重新配对 Link」。"
        elif link_state == "connected":
            code = "healthy"
            level = "ok"
            title = "Persona Link 已连接"
            detail = "本机进程在线、Link 状态已连接（未配置独立 Hub HTTP 探测目标）。"
            suggestion = "如需端到端 Hub 探测，请在配置中设置 Hub 地址或集群适配脚本。"

    # 4-layer compact status strip
    if local_ok:
        p_detail = f"node {local['node_pids'][0]} · link {local['link_pids'][0]}"
        local_layer = {"id": "local_proc", "label": "本机进程", "status": "ok", "value": "运行中", "detail": p_detail}
    else:
        missing = []
        if not local["node_running"]:
            missing.append("node 缺失")
        if not local["link_running"]:
            missing.append("link 缺失")
        local_layer = {"id": "local_proc", "label": "本机进程", "status": "error", "value": "异常", "detail": " / ".join(missing)}

    if ls.get("error"):
        link_layer = {"id": "link", "label": "Persona Link", "status": "error", "value": "不可读", "detail": ls["error"]}
    elif link_state == "connected":
        age = _fmt_age(ls.get("last_seen_age_sec"))
        link_layer = {"id": "link", "label": "Persona Link", "status": "ok", "value": "已连接", "detail": f"心跳 {age}" if age else "在线"}
    else:
        age = _fmt_age(ls.get("last_seen_age_sec"))
        lval = "等待连接" if link_state == "listening" else (link_state or "未连接")
        link_layer = {"id": "link", "label": "Persona Link", "status": "warn", "value": lval, "detail": f"上次在线 {age}" if age else ""}

    if not hub.get("target"):
        net_layer = {"id": "hub_net", "label": "Hub 连通", "status": "muted", "value": "未配置", "detail": "无探测地址"}
    elif hub.get("http_ok"):
        lat = f"{hub['tcp_latency_ms']}ms" if hub.get("tcp_latency_ms") is not None else "200 OK"
        net_layer = {"id": "hub_net", "label": "Hub 连通", "status": "ok", "value": "可达", "detail": lat}
    elif hub.get("tcp_ok"):
        net_layer = {"id": "hub_net", "label": "Hub 连通", "status": "warn", "value": "端口通但健康异常", "detail": hub.get("http_error") or ""}
    elif hub.get("dns_ok") is False:
        net_layer = {"id": "hub_net", "label": "Hub 连通", "status": "error", "value": "DNS 失败", "detail": hub.get("dns_error") or ""}
    else:
        ek = "拒绝连接" if hub.get("tcp_error") == "connection_refused" else ("超时" if hub.get("tcp_error") == "timeout" else "不可达")
        net_layer = {"id": "hub_net", "label": "Hub 连通", "status": "error", "value": ek, "detail": f":{hub['target']['port']}"}

    if cluster.get("ok") and cur_pod:
        s_status = "ok" if (cur_pod_status == "Running" and service.get("ready_replicas", 0) >= 1) else (
            "warn" if cur_pod_status in ("Initializing", "Running") and not mount_events else "error"
        )
        svc_layer = {
            "id": "hub_svc", "label": "Hub 服务 / Pod", "status": s_status,
            "value": cur_pod_status or service.get("status") or "未知",
            "detail": cur_pod_node or cur_pod_name,
        }
    elif cluster.get("configured") and not cluster.get("ok"):
        svc_layer = {"id": "hub_svc", "label": "Hub 服务 / Pod", "status": "warn", "value": "查询失败", "detail": cluster.get("error") or ""}
    elif shared:
        lock_s = shared.get("lock_state") or "unknown"
        svc_layer = {
            "id": "hub_svc", "label": "Hub 服务 / Pod",
            "status": "ok" if lock_s == "held" and hub.get("http_ok") else ("warn" if lock_s == "held" else "error"),
            "value": "锁持有中" if lock_s == "held" else ("锁已释放" if lock_s == "free" else "未接集群API"),
            "detail": _fmt_age(shared.get("hub_log_age_sec")) or "",
        }
    else:
        svc_layer = {"id": "hub_svc", "label": "Hub 服务 / Pod", "status": "muted", "value": "未配置", "detail": "可选"}

    # Chronological-ish timeline (most informative events, capped at 12)
    timeline = []
    if shared.get("hub_tail"):
        last_hub_line = shared["hub_tail"][-1]
        timeline.append({
            "time": _parse_line_ts(last_hub_line),
            "source": "hub",
            "level": "info" if hub.get("http_ok") else "warn",
            "text": f"hub.log 最后记录：{last_hub_line}",
        })
    if local["link_log"]["last_stream_ended"]:
        line = local["link_log"]["last_stream_ended"]
        timeline.append({"time": _parse_line_ts(line), "source": "local", "level": "warn", "text": f"连接断开：{line}"})
    if local["link_log"]["last_stream_started"]:
        line = local["link_log"]["last_stream_started"]
        timeline.append({"time": _parse_line_ts(line), "source": "local", "level": "info", "text": f"连接建立：{line}"})
    for alert in local["node_log"]["alerts"][-3:]:
        timeline.append({
            "time": _parse_line_ts(alert),
            "source": "local",
            "level": "error" if "send_error" in alert else "warn",
            "text": alert,
        })
    for ev in events[:6]:
        lvl = "error" if ev.get("type") == "Warning" and ev.get("reason") in ("FailedMount", "FailedScheduling", "Failed", "BackOff") else (
            "warn" if ev.get("type") == "Warning" else "info"
        )
        cnt = f" (x{ev['count']})" if ev.get("count", 1) > 1 else ""
        timeline.append({
            "time": ev.get("time") or "",
            "source": "cluster",
            "level": lvl,
            "text": f"[{ev.get('reason') or 'Event'}]{cnt} {ev.get('message') or ''}",
        })
    if shared.get("latest_personad"):
        line = shared["latest_personad"]
        timeline.append({"time": _parse_line_ts(line), "source": "hub", "level": "info", "text": line})
    timeline = timeline[:12]

    restart_avail = bool(cluster.get("capabilities", {}).get("restart_pod") and pods)
    reconnect_avail = bool(cfg["reconnect_cmd"])
    actions = {
        "restart_pod": {
            "available": restart_avail,
            "recommended": restart_avail and code in ("hub_pod_mount_failed", "hub_pod_crashloop", "hub_process_down", "hub_unreachable"),
            "pod": cur_pod_name,
        },
        "reconnect": {
            "available": reconnect_avail,
            "recommended": reconnect_avail and code == "link_disconnected",
        },
    }

    layers = [local_layer, link_layer, net_layer, svc_layer]
    summary_lines = [
        f"Persona 诊断结论：{title} [{code}]",
        detail,
        f"建议：{suggestion}",
        "",
        "分层状态：",
    ]
    for lay in layers:
        extra = f" ({lay['detail']})" if lay.get("detail") else ""
        summary_lines.append(f"- {lay['label']}: {lay['value']}{extra}")
    if cur_pod:
        summary_lines.append(f"\n当前 Pod: {cur_pod_name} | 状态: {cur_pod_status} | 节点: {cur_pod_node or '-'}")
    if events:
        summary_lines.append("\n最近集群事件：")
        for ev in events[:5]:
            summary_lines.append(f"- {ev.get('time')} {ev.get('reason')} (x{ev.get('count', 1)}): {_clip(ev.get('message'), 220)}")
    if timeline:
        summary_lines.append("\n关键时间线：")
        for item in timeline[:6]:
            t = f"{item['time']} " if item.get("time") else ""
            summary_lines.append(f"- [{item['source']}] {t}{_clip(item['text'], 200)}")

    return (
        {"code": code, "level": level, "title": title, "detail": detail, "suggestion": suggestion, "warnings": warnings},
        layers,
        timeline,
        actions,
        "\n".join(summary_lines),
    )


def diagnose(env_file=None, *, persona_home=None, hub_url=None, root=None):
    """Run end-to-end local + Hub + optional cluster diagnostics and return a structured report."""
    cfg = load_config(env_file, persona_home=persona_home, hub_url=hub_url, root=root)
    redact = make_redactor(cfg["persona_home"])
    local = _inspect_local(cfg, redact)
    target = _resolve_hub_target(cfg, local["link_status"])
    hub = _inspect_hub(cfg, target, redact)
    cluster = _inspect_cluster(cfg, redact)
    verdict, layers, timeline, actions, summary_text = _synthesize(local, hub, cluster, cfg)
    return {
        "ok": True,
        "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "verdict": verdict,
        "layers": layers,
        "timeline": timeline,
        "actions": actions,
        "local": local,
        "hub": hub,
        "cluster": cluster,
        "summary_text": summary_text,
    }


def hub_action(action, *, pod_name=None, confirmed=False, env_file=None, persona_home=None, root=None):
    """Execute an allowlisted recovery action (restart-pod or reconnect)."""
    op = str(action or "").strip()
    if op not in ("restart-pod", "reconnect"):
        raise PersonaDiagError(f"不支持的 Persona 恢复操作：{op}", 400)
    cfg = load_config(env_file, persona_home=persona_home, root=root)
    redact = make_redactor(cfg["persona_home"])

    if op == "restart-pod":
        if confirmed is not True:
            raise PersonaDiagError("请先确认重启 Hub Pod", 400)
        if not cfg["hub_cmd"]:
            raise PersonaDiagError("未配置 Hub 控制脚本 (WEBCLI_PERSONA_HUB_CMD)", 503)
        pod = str(pod_name or "").strip()
        if pod and not POD_NAME_RE.fullmatch(pod):
            raise PersonaDiagError("无效的 Pod 名称", 400)
        argv = shlex.split(cfg["hub_cmd"]) + ["restart-pod"]
        if pod:
            argv += ["--pod", pod]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=25)
        except FileNotFoundError:
            raise PersonaDiagError("未找到 Hub 控制脚本", 503) from None
        except subprocess.TimeoutExpired:
            raise PersonaDiagError("重启 Hub Pod 请求超时，请刷新状态确认", 504) from None
        except (OSError, ValueError):
            raise PersonaDiagError("无法运行 Hub 控制脚本", 503) from None
        raw = (proc.stdout or proc.stderr or "").strip()
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            raise PersonaDiagError("Hub 控制脚本返回了无法解析的结果", 502) from None
        if proc.returncode != 0 or not data.get("ok"):
            raise PersonaDiagError(_clip(redact(data.get("error") or "重启 Hub Pod 失败"), 240), 502)
        return {
            "ok": True,
            "action": "restart-pod",
            "pod": redact(data.get("pod") or pod),
            "status": redact(data.get("status") or "Terminating"),
            "message": _clip(redact(data.get("message") or "已触发 Pod 重启"), 240),
        }

    # reconnect
    if not cfg["reconnect_cmd"]:
        raise PersonaDiagError("未配置重新配对脚本 (WEBCLI_PERSONA_RECONNECT_CMD)", 503)
    try:
        argv = shlex.split(cfg["reconnect_cmd"])
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        raise PersonaDiagError("未找到重新配对脚本", 503) from None
    except subprocess.TimeoutExpired:
        raise PersonaDiagError("重新配对超时，请稍后检查 Link 状态", 504) from None
    except (OSError, ValueError):
        raise PersonaDiagError("无法运行重新配对脚本", 503) from None
    output = _clip(redact((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip(), 320)
    if proc.returncode != 0:
        raise PersonaDiagError(output or "重新配对失败", 502)
    return {
        "ok": True,
        "action": "reconnect",
        "message": output or "已执行重新配对",
    }
