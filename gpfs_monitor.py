"""GPFS / shared persistent-volume monitor: IO throughput/IOPS, latency probes,
D-state blocking, IO pressure (PSI), capacity/inodes, and overload classification.

Why /proc/<pid>/io (rchar/wchar/syscr/syscw) + D-state wchan + latency probes?
- Clustered filesystems like GPFS bypass the local block layer, so cgroup io.stat
  and /proc/<pid>/io read_bytes/write_bytes only capture local block I/O.
- Per-process rchar/wchar/syscr/syscw capture real VFS/GPFS read/write bytes and syscall IOPS.
- When GPFS is overloaded, threads stall in kernel uninterruptible sleep ('D' state) on
  GPFS wait channels such as `cxiWaitEventWait` or semaphore `down`.
- Lightweight timeout-guarded metadata (statvfs/stat) and optional 4 KiB write+fsync probes
  directly measure storage responsiveness without ever hanging the caller.
"""
import os
import re
import tempfile
import threading
import time

CG = "/sys/fs/cgroup"
DEFAULT_MOUNT = os.path.realpath(
    os.environ.get("WEBCLI_GPFS_MOUNT") or os.environ.get("WEBCLI_ROOT") or os.path.expanduser("~")
)
PROBE_DIR = os.environ.get("WEBCLI_PROBE_DIR") or os.environ.get("TMPDIR") or tempfile.gettempdir()

# Wait channels that strongly indicate GPFS RPC/token waits or VFS/inode lock contention
GPFS_WCHAN_PREFIXES = ("cxi", "gpfs", "mmfs", "kx")
CONTENTION_WCHANS = {
    "down", "down_read", "down_write", "down_killable",
    "rwsem_down_read_slowpath", "rwsem_down_write_slowpath",
    "inode_lock", "bit_wait_io", "folio_wait_bit", "wait_on_page_bit",
    "io_schedule", "blk_mq_get_tag", "rq_qos_throttle",
}

GROUPS = [  # Keep consistent with monitor.py
    ("Claude", r"/claude/bin/claude\b|\bclaude\b"),
    ("Codex", r"/bin/codex\b|codex-resources/|\bcodex\b"),
    ("Agy", r"/agy/bin/agy\b|antigravity"),
    ("测试", r"pytest|unittest|jest|vitest"),
    ("Persona", r"persona"),
    ("浏览器", r"chrom"),
    ("Docker", r"\bdocker\b|containerd"),
    ("Git", r"\bgit\b|git-remote"),
    ("Node", r"\bnode\b"),
    ("code-server", r"code-server"),
    ("webcli", r"webcli/server\.py"),
]
GROUP_RE = [(label, re.compile(p)) for label, p in GROUPS]
CONV_ID_RE = re.compile(r"(?:--session-id|--resume|--conversation)\s+([0-9a-f-]{36})")


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _is_gpfs_wchan(wchan):
    if not wchan:
        return False
    low = wchan.lower()
    if any(low.startswith(p) for p in GPFS_WCHAN_PREFIXES):
        return True
    return wchan in CONTENTION_WCHANS


def _mount_info(mount=DEFAULT_MOUNT):
    best = None
    target = os.path.realpath(mount)
    for line in _read("/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        dev, mnt, fstype, opts = parts[0], parts[1], parts[2], parts[3]
        if target == mnt or target.startswith(mnt.rstrip("/") + "/"):
            if best is None or len(mnt) > len(best["mount"]):
                best = {"device": dev, "mount": mnt, "fstype": fstype, "opts": opts}
    ver = _read("/proc/fs/gpfs/version").strip()
    if best is None:
        best = {"device": "", "mount": mount, "fstype": "unknown", "opts": ""}
    best["kernel_version"] = ver
    return best


def _io_pressure():
    txt = _read(f"{CG}/io.pressure")
    out = {"some10": None, "some60": None, "some300": None, "full10": None, "full60": None}
    for kind in ("some", "full"):
        m = re.search(rf"{kind}\s+avg10=([\d.]+)\s+avg60=([\d.]+)\s+avg300=([\d.]+)", txt)
        if m:
            out[f"{kind}10"] = float(m.group(1))
            out[f"{kind}60"] = float(m.group(2))
            if kind == "some":
                out["some300"] = float(m.group(3))
    return out


def _cgroup_io_stat():
    """Sum cgroup block-layer io.stat (deduplicating dm/base partition when identical)."""
    rows = []
    for line in _read(f"{CG}/io.stat").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        kv = {}
        for item in parts[1:]:
            if "=" in item:
                k, v = item.split("=", 1)
                if v.isdigit():
                    kv[k] = int(v)
        rows.append((parts[0], kv))
    if not rows:
        return {"rbytes": 0, "wbytes": 0, "rios": 0, "wios": 0}
    # When LVM/device-mapper (253:x) sits on top of block dev (8:x), both report the same bytes;
    # take the max across devices rather than double-counting stacked layers.
    return {
        "rbytes": max(kv.get("rbytes", 0) for _, kv in rows),
        "wbytes": max(kv.get("wbytes", 0) for _, kv in rows),
        "rios": max(kv.get("rios", 0) for _, kv in rows),
        "wios": max(kv.get("wios", 0) for _, kv in rows),
    }


def _host_stat():
    line = ""
    for ln in _read("/proc/stat").splitlines():
        if ln.startswith("cpu "):
            line = ln
            break
    fields = [int(x) for x in line.split()[1:] if x.isdigit()] if line else []
    total = sum(fields)
    iowait = fields[4] if len(fields) > 4 else 0
    la_parts = _read("/proc/loadavg").split()
    loadavg = [float(la_parts[0]), float(la_parts[1]), float(la_parts[2])] if len(la_parts) >= 3 else []
    return {"total_ticks": total, "iowait_ticks": iowait, "loadavg": loadavg}


def _run_with_timeout(fn, timeout=2.5):
    """Run a potentially blocking GPFS syscall in a daemon thread with a hard timeout."""
    box = {}

    def target():
        try:
            box["res"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["err"] = str(exc)

    th = threading.Thread(target=target, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        return None, "timeout"
    if "err" in box:
        return None, box["err"]
    return box.get("res"), None


def _probe_meta_and_capacity(mount):
    t0 = time.perf_counter()
    sv = os.statvfs(mount)
    t1 = time.perf_counter()
    os.stat(mount)
    t2 = time.perf_counter()
    total_b = sv.f_blocks * sv.f_frsize
    avail_b = sv.f_bavail * sv.f_frsize
    free_b = sv.f_bfree * sv.f_frsize
    used_b = max(0, total_b - free_b)
    files_total = sv.f_files
    files_free = sv.f_ffree
    files_used = max(0, files_total - files_free)
    return {
        "meta_ms": round((t1 - t0) * 1000.0, 2),
        "stat_ms": round((t2 - t1) * 1000.0, 2),
        "capacity": {
            "total": total_b,
            "used": used_b,
            "avail": avail_b,
            "used_pct": round(used_b / total_b * 100.0, 1) if total_b else 0.0,
            "inodes_total": files_total,
            "inodes_used": files_used,
            "inodes_free": files_free,
            "inodes_pct": round(files_used / files_total * 100.0, 1) if files_total else 0.0,
        },
    }


def _probe_rw_sync(probe_dir):
    os.makedirs(probe_dir, exist_ok=True)
    path = os.path.join(probe_dir, f".webcli-gpfs-probe-{os.getpid()}-{threading.get_ident()}")
    payload = b"G" * 4096
    t0 = time.perf_counter()
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        t1 = time.perf_counter()
        os.fsync(fd)
        t2 = time.perf_counter()
    finally:
        os.close(fd)
    t3 = time.perf_counter()
    try:
        with open(path, "rb") as f:
            _ = f.read()
        t4 = time.perf_counter()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    t5 = time.perf_counter()
    return {
        "open_write_ms": round((t1 - t0) * 1000.0, 2),
        "fsync_ms": round((t2 - t1) * 1000.0, 2),
        "write_total_ms": round((t3 - t0) * 1000.0, 2),
        "read_ms": round((t4 - t3) * 1000.0, 2),
        "unlink_ms": round((t5 - t4) * 1000.0, 2),
        "roundtrip_ms": round((t5 - t0) * 1000.0, 2),
        "time": time.time(),
    }


def scan_procs_io(*, exclude_self=True):
    """Scan all Pod processes for /proc/<pid>/io counters and D-state GPFS waits."""
    my_pid = os.getpid() if exclude_self else -1
    procs = []
    wchan_counts = {}
    total_d_threads = 0
    gpfs_d_threads = 0
    d_procs = 0
    gpfs_d_procs = 0
    sum_rchar = sum_wchar = sum_syscr = sum_syscw = 0
    sum_rbytes = sum_wbytes = 0

    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == my_pid:
            continue
        stat_txt = _read(f"/proc/{pid}/stat")
        if not stat_txt or ")" not in stat_txt:
            continue
        fields = stat_txt.rsplit(")", 1)[1].split()
        if len(fields) < 20:
            continue
        pstate = fields[0]
        ppid = int(fields[1])
        start = int(fields[19])

        io_txt = _read(f"/proc/{pid}/io")
        rchar = wchar = syscr = syscw = rbytes = wbytes = 0
        if io_txt:
            for ln in io_txt.splitlines():
                if ":" not in ln:
                    continue
                k, v = ln.split(":", 1)
                k = k.strip()
                v = v.strip()
                if not v.isdigit():
                    continue
                iv = int(v)
                if k == "rchar":
                    rchar = iv
                elif k == "wchar":
                    wchar = iv
                elif k == "syscr":
                    syscr = iv
                elif k == "syscw":
                    syscw = iv
                elif k == "read_bytes":
                    rbytes = iv
                elif k == "write_bytes":
                    wbytes = iv
        sum_rchar += rchar
        sum_wchar += wchar
        sum_syscr += syscr
        sum_syscw += syscw
        sum_rbytes += rbytes
        sum_wbytes += wbytes

        p_d = 0
        p_gpfs_d = 0
        p_wchans = {}
        try:
            tids = os.listdir(f"/proc/{pid}/task")
        except OSError:
            tids = []
        for tid in tids:
            ts = _read(f"/proc/{pid}/task/{tid}/stat")
            if not ts or ")" not in ts:
                continue
            tf = ts.rsplit(")", 1)[1].split()
            if not tf or tf[0] != "D":
                continue
            p_d += 1
            wc = _read(f"/proc/{pid}/task/{tid}/wchan").strip() or "unknown"
            wchan_counts[wc] = wchan_counts.get(wc, 0) + 1
            p_wchans[wc] = p_wchans.get(wc, 0) + 1
            if _is_gpfs_wchan(wc):
                p_gpfs_d += 1

        if p_d:
            total_d_threads += p_d
            d_procs += 1
        if p_gpfs_d:
            gpfs_d_threads += p_gpfs_d
            gpfs_d_procs += 1

        raw_cmd = _read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()
        if not raw_cmd:
            raw_cmd = "[" + (_read(f"/proc/{pid}/comm").strip() or str(pid)) + "]"
        group = next((label for label, rx in GROUP_RE if rx.search(raw_cmd)), "其他")
        cm = CONV_ID_RE.search(raw_cmd)
        top_wchan = max(p_wchans.items(), key=lambda kv: kv[1])[0] if p_wchans else ""

        procs.append({
            "pid": pid,
            "ppid": ppid,
            "start": start,
            "state": pstate,
            "d_threads": p_d,
            "gpfs_d_threads": p_gpfs_d,
            "wchan": top_wchan,
            "rchar": rchar,
            "wchar": wchar,
            "syscr": syscr,
            "syscw": syscw,
            "rbytes": rbytes,
            "wbytes": wbytes,
            "cmd": raw_cmd[:160],
            "group": group,
            "conv_id": cm.group(1) if cm else None,
        })

    top_wchans = sorted(wchan_counts.items(), key=lambda kv: kv[1], reverse=True)[:8]
    return {
        "procs": procs,
        "totals": {
            "rchar": sum_rchar,
            "wchar": sum_wchar,
            "syscr": sum_syscr,
            "syscw": sum_syscw,
            "rbytes": sum_rbytes,
            "wbytes": sum_wbytes,
        },
        "blocked": {
            "d_threads": total_d_threads,
            "gpfs_d_threads": gpfs_d_threads,
            "d_procs": d_procs,
            "gpfs_d_procs": gpfs_d_procs,
            "wchans": [{"name": k, "count": v} for k, v in top_wchans],
        },
    }


def evaluate_overload(*, latency, blocked, capacity, psi, host_iowait_pct=None):
    """Compute a 0..100 GPFS overload score, severity level ('ok'|'warn'|'crit'), and reasons."""
    score = 0
    level = "ok"
    reasons = []

    def bump(lv, pts, reason):
        nonlocal score, level
        score = max(score, pts)
        if lv == "crit" or (lv == "warn" and level == "ok"):
            level = lv
        if reason:
            reasons.append(reason)

    meta_ms = latency.get("meta_ms")
    write_ms = latency.get("write_total_ms")
    if latency.get("meta_timeout") or latency.get("rw_timeout"):
        bump("crit", 98, "GPFS 探测超时 (>2.5s)")
    else:
        if meta_ms is not None:
            if meta_ms >= 300:
                bump("crit", 90, f"元数据延迟极高 ({meta_ms:.0f} ms)")
            elif meta_ms >= 80:
                bump("warn", 60, f"元数据延迟偏高 ({meta_ms:.0f} ms)")
            else:
                score = max(score, min(35, int(meta_ms / 80 * 35)))
        if write_ms is not None:
            if write_ms >= 500:
                bump("crit", 92, f"写入+fsync 过慢 ({write_ms:.0f} ms)")
            elif write_ms >= 150:
                bump("warn", 68, f"写入+fsync 偏慢 ({write_ms:.0f} ms)")
            else:
                score = max(score, min(40, int(write_ms / 150 * 40)))

    gd = blocked.get("gpfs_d_threads", 0)
    td = blocked.get("d_threads", 0)
    gp = blocked.get("gpfs_d_procs", 0)
    if gd >= 10 or gp >= 5:
        bump("crit", min(96, 78 + gd), f"{gd} 个线程阻塞在 GPFS ({gp} 进程)")
    elif gd >= 3 or gp >= 2:
        bump("warn", min(75, 50 + gd * 3), f"{gd} 个线程阻塞在 GPFS ({gp} 进程)")
    elif td >= 3:
        bump("warn", 48, f"{td} 个线程处于 D 状态等待 I/O")
    elif gd > 0:
        score = max(score, 25 + gd * 8)

    psi_some = psi.get("some10")
    if psi_some is not None:
        if psi_some >= 35:
            bump("crit", 88, f"Pod I/O 压力极高 ({psi_some:.1f}%)")
        elif psi_some >= 10:
            bump("warn", 62, f"Pod I/O 压力偏高 ({psi_some:.1f}%)")

    if host_iowait_pct is not None:
        if host_iowait_pct >= 35:
            bump("crit", 85, f"宿主机 iowait 极高 ({host_iowait_pct:.1f}%)")
        elif host_iowait_pct >= 15:
            bump("warn", 58, f"宿主机 iowait 偏高 ({host_iowait_pct:.1f}%)")

    if capacity:
        up = capacity.get("used_pct", 0)
        ip = capacity.get("inodes_pct", 0)
        if up >= 95:
            bump("crit", 95, f"持久盘空间将满 ({up:.1f}%)")
        elif up >= 88:
            bump("warn", 65, f"持久盘空间偏满 ({up:.1f}%)")
        if ip >= 93:
            bump("crit", 94, f"Inode 将耗尽 ({ip:.1f}%)")
        elif ip >= 85:
            bump("warn", 64, f"Inode 使用偏高 ({ip:.1f}%)")

    label = {"ok": "正常", "warn": "繁忙", "crit": "过载"}[level]
    return {"level": level, "label": label, "score": min(100, int(score)), "reasons": reasons}


def collect_snapshot(*, mount=DEFAULT_MOUNT, probe="meta", probe_dir=PROBE_DIR, probe_timeout=2.5, exclude_self=True):
    """Collect one stateless GPFS + Pod IO snapshot (safe to call from tools.py or monitor.py)."""
    now = time.time()
    mount_meta = _mount_info(mount)
    psi = _io_pressure()
    cg_io = _cgroup_io_stat()
    host = _host_stat()
    proc_scan = scan_procs_io(exclude_self=exclude_self)

    latency = {
        "meta_ms": None,
        "stat_ms": None,
        "meta_timeout": False,
        "write_total_ms": None,
        "open_write_ms": None,
        "fsync_ms": None,
        "read_ms": None,
        "unlink_ms": None,
        "roundtrip_ms": None,
        "rw_timeout": False,
        "rw_time": None,
    }
    capacity = None

    if probe in ("meta", "full"):
        res, err = _run_with_timeout(lambda: _probe_meta_and_capacity(mount), timeout=probe_timeout)
        if err == "timeout":
            latency["meta_timeout"] = True
            latency["meta_ms"] = round(probe_timeout * 1000.0, 1)
        elif res:
            latency["meta_ms"] = res["meta_ms"]
            latency["stat_ms"] = res["stat_ms"]
            capacity = res["capacity"]

    if probe == "full":
        rw_dir = probe_dir if os.path.isdir(os.path.dirname(probe_dir)) else mount
        res, err = _run_with_timeout(lambda: _probe_rw_sync(rw_dir), timeout=probe_timeout)
        if err == "timeout":
            latency["rw_timeout"] = True
            latency["write_total_ms"] = round(probe_timeout * 1000.0, 1)
        elif res:
            latency.update({
                "open_write_ms": res["open_write_ms"],
                "fsync_ms": res["fsync_ms"],
                "write_total_ms": res["write_total_ms"],
                "read_ms": res["read_ms"],
                "unlink_ms": res["unlink_ms"],
                "roundtrip_ms": res["roundtrip_ms"],
                "rw_time": res["time"],
            })

    overload = evaluate_overload(latency=latency, blocked=proc_scan["blocked"], capacity=capacity, psi=psi)
    return {
        "time": now,
        "mount": mount_meta,
        "capacity": capacity,
        "latency": latency,
        "psi": psi,
        "cgroup_io": cg_io,
        "host": host,
        "blocked": proc_scan["blocked"],
        "totals": proc_scan["totals"],
        "procs": proc_scan["procs"],
        "overload": overload,
    }


class GpfsMonitor:
    """Stateful GPFS collector used by monitor.py (computes live IO rates and caches rw probe)."""

    def __init__(self, mount=DEFAULT_MOUNT, probe_dir=PROBE_DIR, rw_interval=15.0):
        self.mount = mount
        self.probe_dir = probe_dir
        self.rw_interval = rw_interval
        self.prev_time = None
        self.prev_procs = {}  # pid -> (start, rchar, wchar, syscr, syscw)
        self.prev_cg = None
        self.prev_host = None
        self.last_rw = None
        self.last_rw_at = 0.0
        self._probing = False

    def sample(self, roots=None):
        now = time.time()
        do_rw = (now - self.last_rw_at) >= self.rw_interval and not self._probing
        if do_rw:
            self._probing = True
        try:
            snap = collect_snapshot(
                mount=self.mount,
                probe="full" if do_rw else "meta",
                probe_dir=self.probe_dir,
                exclude_self=False,
            )
        finally:
            if do_rw:
                self._probing = False
                self.last_rw_at = now
                if snap["latency"].get("rw_time") or snap["latency"].get("rw_timeout"):
                    self.last_rw = {
                        k: snap["latency"][k]
                        for k in ("open_write_ms", "fsync_ms", "write_total_ms", "read_ms", "unlink_ms", "roundtrip_ms", "rw_timeout", "rw_time")
                    }

        if not do_rw and self.last_rw:
            snap["latency"].update(self.last_rw)

        dt = now - self.prev_time if self.prev_time and now > self.prev_time else None
        read_bps = write_bps = read_iops = write_iops = None
        blk_read_bps = blk_write_bps = blk_rios = blk_wios = None
        host_iowait_pct = None

        parent_map = {p["pid"]: p["ppid"] for p in snap["procs"]}

        def owner(pid):
            if not roots:
                return None
            for _ in range(64):
                if pid in roots:
                    return roots[pid]
                pid = parent_map.get(pid)
                if not pid:
                    return None
            return None

        curr_procs = {}
        proc_rows = []
        tot_r_delta = tot_w_delta = tot_sr_delta = tot_sw_delta = 0
        for p in snap["procs"]:
            pid, start = p["pid"], p["start"]
            curr_procs[pid] = (start, p["rchar"], p["wchar"], p["syscr"], p["syscw"])
            prev = self.prev_procs.get(pid)
            if dt and prev and prev[0] == start:
                dr = max(0, p["rchar"] - prev[1])
                dw = max(0, p["wchar"] - prev[2])
                dsr = max(0, p["syscr"] - prev[3])
                dsw = max(0, p["syscw"] - prev[4])
                tot_r_delta += dr
                tot_w_delta += dw
                tot_sr_delta += dsr
                tot_sw_delta += dsw
                rbps, wbps, iops = dr / dt, dw / dt, (dsr + dsw) / dt
            else:
                rbps = wbps = iops = 0.0
            row = {
                "pid": pid,
                "state": p["state"],
                "d_threads": p["d_threads"],
                "gpfs_d_threads": p["gpfs_d_threads"],
                "wchan": p["wchan"],
                "read_bps": rbps,
                "write_bps": wbps,
                "iops": iops,
                "rchar": p["rchar"],
                "wchar": p["wchar"],
                "cmd": p["cmd"],
                "group": p["group"],
                "conv_id": p["conv_id"],
            }
            proc_rows.append(row)

        if dt:
            read_bps = tot_r_delta / dt
            write_bps = tot_w_delta / dt
            read_iops = tot_sr_delta / dt
            write_iops = tot_sw_delta / dt
            if self.prev_cg:
                cg = snap["cgroup_io"]
                blk_read_bps = max(0, cg["rbytes"] - self.prev_cg["rbytes"]) / dt
                blk_write_bps = max(0, cg["wbytes"] - self.prev_cg["wbytes"]) / dt
                blk_rios = max(0, cg["rios"] - self.prev_cg["rios"]) / dt
                blk_wios = max(0, cg["wios"] - self.prev_cg["wios"]) / dt
            if self.prev_host:
                ht = snap["host"]
                dtot = ht["total_ticks"] - self.prev_host["total_ticks"]
                diow = max(0, ht["iowait_ticks"] - self.prev_host["iowait_ticks"])
                host_iowait_pct = round(diow / dtot * 100.0, 2) if dtot > 0 else 0.0

        self.prev_time = now
        self.prev_procs = curr_procs
        self.prev_cg = snap["cgroup_io"]
        self.prev_host = snap["host"]

        proc_rows.sort(
            key=lambda r: (r["gpfs_d_threads"], r["d_threads"], r["read_bps"] + r["write_bps"], r["iops"], r["rchar"] + r["wchar"]),
            reverse=True,
        )
        top_io = proc_rows[:12]
        for r in top_io:
            o = owner(r["pid"])
            if o:
                r["session"], r["session_title"] = o

        overload = evaluate_overload(
            latency=snap["latency"],
            blocked=snap["blocked"],
            capacity=snap["capacity"],
            psi=snap["psi"],
            host_iowait_pct=host_iowait_pct,
        )
        return {
            "time": now,
            "mount": snap["mount"],
            "capacity": snap["capacity"],
            "latency": snap["latency"],
            "psi": snap["psi"],
            "host": {"loadavg": snap["host"]["loadavg"], "iowait_pct": host_iowait_pct},
            "io": {
                "read_bps": read_bps,
                "write_bps": write_bps,
                "read_iops": read_iops,
                "write_iops": write_iops,
                "blk_read_bps": blk_read_bps,
                "blk_write_bps": blk_write_bps,
                "blk_rios": blk_rios,
                "blk_wios": blk_wios,
            },
            "blocked": snap["blocked"],
            "overload": overload,
            "top": top_io,
        }
