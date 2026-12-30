#!/usr/bin/env python3
"""Shared remote-browser (noVNC / RFB) backend helper for webcli.

Supports both:
- Native Tornado mode (imported by server.py for /api/browser/* and /ws/browser)
- Zero-restart fallback mode (imported by tools.py and run over webcli's shell PTY API)

All host-specific paths are configured via environment variables or ./.env:
  WEBCLI_BROWSER_SOCK      Unix socket path (e.g. /path/to/rfb.sock) or loopback TCP (e.g. 127.0.0.1:5900)
  WEBCLI_BROWSER_CMD       Optional control CLI supporting: status | start | stop | restart | browser-restart
  WEBCLI_BROWSER_OPEN_CMD  Optional command that accepts a URL as its final argument
  WEBCLI_BROWSER_TYPE_CMD  Optional command that accepts text to paste/type as its final argument
  WEBCLI_BROWSER_TITLE     Optional display title (default: "浏览器")
"""
import ipaddress
import os
import re
import selectors
import shlex
import signal
import socket
import stat
import subprocess
import termios
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ENV_FILE = os.path.join(HERE, ".env")
RFB_READY_MARKER = b"__WEBCLI_RFB_READY__\n"
RFB_ERR_PREFIX = b"__WEBCLI_RFB_ERR__:"
BRIDGE_BUF_LIMIT = 4 * 1024 * 1024
BRIDGE_CHUNK = 65536
CONTROL_OPS = frozenset({"start", "stop", "restart", "browser-restart", "app-restart"})
PROFILES = {
    "browser": {
        "prefix": "WEBCLI_BROWSER_",
        "title": "浏览器",
        "ws_path": "ws/browser",
        "restart_op": "browser-restart",
        "app_component": "browser",
        "allow_open_url": True,
    },
    "wechat": {
        "prefix": "WEBCLI_WECHAT_",
        "title": "微信",
        "ws_path": "ws/wechat",
        "restart_op": "app-restart",
        "app_component": "app",
        "allow_open_url": False,
    },
}
CONFIG_KEYS = (
    "WEBCLI_BROWSER_SOCK",
    "WEBCLI_BROWSER_CMD",
    "WEBCLI_BROWSER_OPEN_CMD",
    "WEBCLI_BROWSER_TYPE_CMD",
    "WEBCLI_BROWSER_TITLE",
)
_STATUS_LINE_RE = re.compile(r"^(\S+)\s+(running|stopped)(?:\s+(\d+))?\s*$")


def _get_profile(profile="browser"):
    if profile not in PROFILES:
        raise BrowserError(f"不支持的远程桌面配置：{profile}", 400)
    return PROFILES[profile]


class BrowserError(Exception):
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
            # Strip trailing inline comment separated by whitespace
            rhs = re.sub(r"\s+#.*$", "", rhs).strip()
            values[key] = rhs
    return values


def load_config(env_file=DEFAULT_ENV_FILE, *, profile="browser"):
    """Load desktop config for a profile from os.environ, falling back to ./.env per key."""
    prof = _get_profile(profile)
    prefix = prof["prefix"]
    keys = (
        f"{prefix}SOCK",
        f"{prefix}CMD",
        f"{prefix}OPEN_CMD",
        f"{prefix}TYPE_CMD",
        f"{prefix}TITLE",
    )
    dotenv = None
    raw = {}
    for key in keys:
        val = os.environ.get(key)
        if val is None or val == "":
            if dotenv is None:
                dotenv = _read_dotenv(env_file)
            val = dotenv.get(key, "")
        raw[key] = (val or "").strip()
    return {
        "profile": profile,
        "sock": raw[f"{prefix}SOCK"],
        "cmd": raw[f"{prefix}CMD"],
        "open_cmd": raw[f"{prefix}OPEN_CMD"] if prof["allow_open_url"] else "",
        "type_cmd": raw[f"{prefix}TYPE_CMD"],
        "title": raw[f"{prefix}TITLE"] or prof["title"],
    }


def _is_loopback_host(host):
    if not host:
        return False
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def parse_rfb_endpoint(raw):
    """Parse Unix socket path or loopback TCP endpoint.

    Returns ("unix", path) or ("tcp", host, port).
    """
    value = (raw or "").strip()
    if not value:
        raise BrowserError("未配置远程浏览器 RFB 地址 (WEBCLI_BROWSER_SOCK)", 503)
    if value.startswith("unix://"):
        path = value[7:]
        if not path.startswith("/"):
            raise BrowserError("RFB Unix socket 路径必须为绝对路径", 400)
        return ("unix", path)
    if value.startswith("/"):
        return ("unix", value)

    tcp_val = value[6:] if value.startswith("tcp://") else value
    host = None
    port_str = None
    if tcp_val.startswith("["):
        end = tcp_val.find("]")
        if end < 0 or end + 2 > len(tcp_val) or tcp_val[end + 1] != ":":
            raise BrowserError(f"无效的 RFB TCP 地址：{value}", 400)
        host = tcp_val[1:end]
        port_str = tcp_val[end + 2:]
    else:
        if ":" not in tcp_val:
            raise BrowserError(f"无效的 RFB 地址：{value}", 400)
        host, port_str = tcp_val.rsplit(":", 1)

    if not _is_loopback_host(host):
        raise BrowserError("RFB TCP 地址仅允许本机回环地址", 400)
    if not port_str.isdigit():
        raise BrowserError(f"无效的 RFB 端口：{port_str}", 400)
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise BrowserError(f"无效的 RFB 端口：{port}", 400)
    return ("tcp", host, port)


def browser_meta(env_file=DEFAULT_ENV_FILE, *, profile="browser"):
    prof = _get_profile(profile)
    cfg = load_config(env_file, profile=profile)
    enabled = False
    if cfg["sock"]:
        try:
            parse_rfb_endpoint(cfg["sock"])
            enabled = True
        except BrowserError:
            enabled = False
    elif cfg["cmd"]:
        enabled = True
    return {
        "enabled": enabled,
        "profile": profile,
        "ws_path": prof["ws_path"],
        "restart_op": prof["restart_op"],
        "can_control": bool(cfg["cmd"]),
        "can_open_url": bool(cfg["open_cmd"]),
        "can_type": bool(cfg["type_cmd"]),
        "title": cfg["title"],
    }


def _unix_socket_listening(path):
    """Return True/False if /proc/net/unix shows a listening stream socket for path, else None."""
    try:
        with open("/proc/net/unix", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    targets = {path, os.path.realpath(path)}
    for line in lines[1:]:
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        flags_hex, sock_type, state, sock_path = parts[3], parts[4], parts[5], parts[7].strip()
        if sock_type != "0001" or state != "01":
            continue
        try:
            if (int(flags_hex, 16) & 0x10000) == 0:
                continue
        except ValueError:
            continue
        if sock_path in targets:
            return True
    return False


def _check_endpoint_ready(endpoint):
    kind = endpoint[0]
    if kind == "unix":
        path = endpoint[1]
        try:
            return stat.S_ISSOCK(os.stat(path).st_mode)
        except OSError:
            return False
    _, host, port = endpoint
    sock = None
    try:
        sock = socket.create_connection((host, port), timeout=0.5)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _parse_components(stdout):
    components = {}
    for line in (stdout or "").splitlines():
        m = _STATUS_LINE_RE.match(line.strip())
        if not m:
            continue
        name, state, pid = m.group(1), m.group(2), m.group(3)
        components[name] = {
            "running": state == "running",
            "pid": int(pid) if pid else None,
        }
    return components


def _tail_text(stdout, stderr, limit=240):
    text = ((stderr or "").strip() or (stdout or "").strip())
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    tail = " / ".join(lines[-3:])
    return tail[:limit] if tail else ""


def browser_status(env_file=DEFAULT_ENV_FILE, *, profile="browser"):
    prof = _get_profile(profile)
    cfg = load_config(env_file, profile=profile)
    label = prof["title"]
    endpoint = None
    endpoint_error = None
    if cfg["sock"]:
        try:
            endpoint = parse_rfb_endpoint(cfg["sock"])
        except BrowserError as exc:
            endpoint_error = str(exc)

    enabled = bool(endpoint is not None or cfg["cmd"])
    sock_ready = _check_endpoint_ready(endpoint) if endpoint is not None else False
    components = {}
    status_error = endpoint_error

    if cfg["cmd"]:
        try:
            argv = shlex.split(cfg["cmd"]) + ["status"]
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            components = _parse_components(proc.stdout)
        except FileNotFoundError:
            status_error = status_error or f"未找到远程{label}控制命令"
        except subprocess.TimeoutExpired:
            status_error = status_error or f"查询远程{label}状态超时"
        except (OSError, ValueError) as exc:
            status_error = status_error or f"查询远程{label}状态失败：{exc}"

    if components:
        desktop_running = components.get("desktop", {}).get("running", sock_ready)
        if not desktop_running:
            sock_ready = False
        running = bool(sock_ready and desktop_running) if endpoint is not None else bool(desktop_running)
        app_comp = components.get(prof["app_component"]) or components.get("app") or components.get("browser")
        app_running = app_comp.get("running", sock_ready) if app_comp else sock_ready
    else:
        if endpoint is not None and endpoint[0] == "unix" and sock_ready:
            listening = _unix_socket_listening(endpoint[1])
            if listening is False:
                sock_ready = False
        running = bool(sock_ready)
        app_running = bool(sock_ready)

    out = {
        "ok": True,
        "profile": profile,
        "enabled": enabled,
        "running": running,
        "sock_ready": bool(sock_ready),
        "browser_running": bool(app_running),
        "app_running": bool(app_running),
        "restart_op": prof["restart_op"],
        "can_control": bool(cfg["cmd"]),
        "can_open_url": bool(cfg["open_cmd"]),
        "can_type": bool(cfg["type_cmd"]),
        "title": cfg["title"],
        "components": components,
    }
    if status_error:
        out["error"] = status_error
    return out


def browser_control(op, env_file=DEFAULT_ENV_FILE, *, profile="browser"):
    if op not in CONTROL_OPS:
        raise BrowserError(f"不支持的操作：{op}", 400)
    prof = _get_profile(profile)
    cfg = load_config(env_file, profile=profile)
    label = prof["title"]
    if not cfg["cmd"]:
        raise BrowserError(f"未配置远程{label}控制命令 ({prof['prefix']}CMD)", 503)
    try:
        argv = shlex.split(cfg["cmd"]) + [op]
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=45,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise BrowserError(f"未找到远程{label}控制命令", 503) from None
    except subprocess.TimeoutExpired:
        raise BrowserError(f"远程{label} {op} 超时", 504) from None
    except (OSError, ValueError) as exc:
        raise BrowserError(f"无法执行远程{label} {op}：{exc}", 502) from None

    if proc.returncode != 0:
        tail = _tail_text(proc.stdout, proc.stderr)
        if op == "stop" and ("stopped" in tail.lower() or "not running" in tail.lower()):
            pass
        else:
            raise BrowserError(tail or f"远程{label} {op} 失败 (exit {proc.returncode})", 502)

    st = browser_status(env_file, profile=profile)
    st["action"] = op
    return st


def normalize_url(raw):
    if not isinstance(raw, str):
        raise BrowserError("请输入有效的网址", 400)
    if re.search(r"[\x00-\x1f\x7f]", raw):
        raise BrowserError("网址包含无效控制字符", 400)
    url = raw.strip()
    if not url:
        raise BrowserError("请输入有效的网址", 400)
    if len(url) > 4096:
        raise BrowserError("网址过长", 400)
    if re.search(r"\s", url):
        raise BrowserError("网址包含无效空格", 400)
    if "://" not in url:
        # Reject explicit non-http(s) URI schemes (javascript:, data:, mailto:, etc.)
        # while still allowing host:port shorthand such as localhost:8080.
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d+(?:[/?#]|$))", url):
            raise BrowserError("仅支持 http:// 或 https:// 网址", 400)
        url = "https://" + url
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise BrowserError("仅支持 http:// 或 https:// 网址", 400)
    return url


def browser_open_url(raw_url, env_file=DEFAULT_ENV_FILE):
    url = normalize_url(raw_url)
    cfg = load_config(env_file)
    if not cfg["open_cmd"]:
        raise BrowserError("未配置远程浏览器打开命令 (WEBCLI_BROWSER_OPEN_CMD)", 503)

    st = browser_status(env_file)
    if not st["sock_ready"] or not st["browser_running"]:
        if st["can_control"]:
            browser_control("start", env_file)
        else:
            raise BrowserError("远程浏览器未运行", 503)

    try:
        argv = shlex.split(cfg["open_cmd"]) + [url]
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except FileNotFoundError:
        raise BrowserError("未找到远程浏览器打开命令", 503) from None
    except (OSError, ValueError) as exc:
        raise BrowserError(f"打开网址失败：{exc}", 502) from None
    return {"ok": True, "url": url}


def browser_type(text, env_file=DEFAULT_ENV_FILE, *, profile="browser"):
    if not isinstance(text, str) or not text:
        raise BrowserError("请输入要发送的文本", 400)
    if len(text) > 8000:
        raise BrowserError("发送文本最多 8000 字", 400)
    if "\x00" in text or re.search(r"[\ud800-\udfff]", text):
        raise BrowserError("文本包含无效字符", 400)
    prof = _get_profile(profile)
    cfg = load_config(env_file, profile=profile)
    label = prof["title"]
    if not cfg["type_cmd"]:
        raise BrowserError(f"未配置远程{label}文本输入命令 ({prof['prefix']}TYPE_CMD)", 503)
    try:
        argv = shlex.split(cfg["type_cmd"]) + [text]
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise BrowserError(f"未找到远程{label}文本输入命令", 503) from None
    except subprocess.TimeoutExpired:
        raise BrowserError("发送文本超时", 504) from None
    except (OSError, ValueError) as exc:
        raise BrowserError(f"发送文本失败：{exc}", 502) from None
    if proc.returncode != 0:
        raise BrowserError(_tail_text(proc.stdout, proc.stderr) or f"发送文本失败 (exit {proc.returncode})", 502)
    return {"ok": True, "length": len(text)}


def _write_all(fd, data):
    mv = memoryview(data)
    sent = 0
    while sent < len(mv):
        n = os.write(fd, mv[sent:])
        if n <= 0:
            raise OSError("short write")
        sent += n


def _connect_endpoint_blocking(endpoint, timeout=5.0):
    kind = endpoint[0]
    if kind == "unix":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(endpoint[1])
        return sock
    _, host, port = endpoint
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    return sock


def run_pty_rfb_bridge(env_file=DEFAULT_ENV_FILE, *, profile="browser"):
    """Bridge raw 8-bit binary RFB traffic between PTY stdin/stdout and the local VNC endpoint."""
    signal.signal(signal.SIGWINCH, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    signal.signal(signal.SIGHUP, lambda *_: os._exit(0))

    if os.isatty(0):
        attrs = termios.tcgetattr(0)
        attrs[0] &= ~(
            termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
            | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON
            | termios.IXOFF | termios.IXANY | termios.IMAXBEL | termios.INPCK
        )
        attrs[1] &= ~termios.OPOST
        attrs[2] = (attrs[2] & ~(termios.CSIZE | termios.PARENB)) | termios.CS8
        attrs[3] &= ~(
            termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN
        )
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(0, termios.TCSANOW, attrs)

    # Silence stderr so warnings or tracebacks never corrupt the binary RFB stream.
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 2)
        if devnull > 2:
            os.close(devnull)
    except OSError:
        pass

    try:
        cfg = load_config(env_file, profile=profile)
        endpoint = parse_rfb_endpoint(cfg["sock"])
        sock = _connect_endpoint_blocking(endpoint, timeout=5.0)
    except BrowserError as exc:
        try:
            _write_all(1, RFB_ERR_PREFIX + str(exc).encode("utf-8", "replace") + b"\n")
        except OSError:
            pass
        os._exit(1)
    except OSError as exc:
        msg = f"无法连接远程桌面 RFB 端点：{exc.strerror or exc}"
        try:
            _write_all(1, RFB_ERR_PREFIX + msg.encode("utf-8", "replace") + b"\n")
        except OSError:
            pass
        os._exit(1)

    try:
        _write_all(1, RFB_READY_MARKER)
    except OSError:
        try:
            sock.close()
        except OSError:
            pass
        os._exit(1)

    os.set_blocking(0, False)
    os.set_blocking(1, False)
    sock.setblocking(False)
    sock_fd = sock.fileno()

    sel = selectors.DefaultSelector()
    to_sock = bytearray()
    to_stdout = bytearray()
    eof_stdin = False
    eof_sock = False

    def sync_interest():
        in_ev = 0 if (eof_stdin or len(to_sock) >= BRIDGE_BUF_LIMIT) else selectors.EVENT_READ
        out_ev = selectors.EVENT_WRITE if to_stdout else 0
        sock_ev = 0
        if not eof_sock and len(to_stdout) < BRIDGE_BUF_LIMIT:
            sock_ev |= selectors.EVENT_READ
        if to_sock:
            sock_ev |= selectors.EVENT_WRITE

        for fd, ev in ((0, in_ev), (1, out_ev), (sock_fd, sock_ev)):
            try:
                key = sel.get_key(fd)
                if ev:
                    if key.events != ev:
                        sel.modify(fd, ev)
                else:
                    sel.unregister(fd)
            except KeyError:
                if ev:
                    sel.register(fd, ev)

    try:
        sync_interest()
        while True:
            if (eof_stdin and not to_sock) or (eof_sock and not to_stdout):
                break
            events = sel.select()
            for key, mask in events:
                fd = key.fd
                if fd == 0 and (mask & selectors.EVENT_READ):
                    try:
                        chunk = os.read(0, BRIDGE_CHUNK)
                    except BlockingIOError:
                        chunk = None
                    except OSError:
                        chunk = b""
                    if chunk == b"":
                        eof_stdin = True
                    elif chunk:
                        to_sock.extend(chunk)
                elif fd == sock_fd and (mask & selectors.EVENT_READ):
                    try:
                        chunk = sock.recv(BRIDGE_CHUNK)
                    except BlockingIOError:
                        chunk = None
                    except OSError:
                        chunk = b""
                    if chunk == b"":
                        eof_sock = True
                    elif chunk:
                        to_stdout.extend(chunk)
                elif fd == sock_fd and (mask & selectors.EVENT_WRITE):
                    try:
                        n = sock.send(to_sock)
                    except BlockingIOError:
                        n = 0
                    except OSError:
                        eof_sock = True
                        to_sock.clear()
                        n = 0
                    if n > 0:
                        del to_sock[:n]
                elif fd == 1 and (mask & selectors.EVENT_WRITE):
                    try:
                        n = os.write(1, to_stdout)
                    except BlockingIOError:
                        n = 0
                    except OSError:
                        eof_stdout_err = True
                        to_stdout.clear()
                        if eof_stdout_err:
                            eof_sock = True
                        n = 0
                    if n > 0:
                        del to_stdout[:n]
            sync_interest()
    finally:
        try:
            sel.close()
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    os._exit(0)
