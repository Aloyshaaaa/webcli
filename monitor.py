"""Pod resource monitor: cgroup CPU/memory against the Pod's limits, plus who is using them.

Cheap enough to run every few seconds on a 1-core Pod: it reads one small /proc file per
process (cmdline only once per process).
"""
import os
import re
import time

import gpfs_monitor

CG = "/sys/fs/cgroup"
HZ = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")

GROUPS = [  # (label, cmdline pattern), first match wins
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


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _kv(text):
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            out[parts[0]] = parts[1]
    return out


def _pressure(name):
    m = re.search(r"some avg10=([\d.]+)", _read(f"{CG}/{name}.pressure"))
    return float(m.group(1)) if m else None


def _mem_total():
    m = re.search(r"MemTotal:\s+(\d+)", _read("/proc/meminfo"))
    return int(m.group(1)) * 1024 if m else 0


class Monitor:
    def __init__(self):
        self.last = None  # (time, usage_usec, nr_periods, nr_throttled)
        self.procs = {}  # pid -> (starttime, ticks)
        self.cmds = {}  # (pid, starttime) -> (cmdline, group)
        self.last_proc_time = None
        self.gpfs = gpfs_monitor.GpfsMonitor()

    def _limits(self):
        q = _read(f"{CG}/cpu.max").split()
        cores = int(q[0]) / int(q[1]) if len(q) == 2 and q[0] != "max" else float(os.cpu_count() or 1)
        mem_max = _read(f"{CG}/memory.max").strip()
        mem_limit = int(mem_max) if mem_max.isdigit() else _mem_total()
        return cores, mem_limit

    def _cmd(self, pid, start):
        key = (pid, start)
        hit = self.cmds.get(key)
        if hit:
            return hit
        raw = _read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()
        if not raw:
            raw = "[" + _read(f"/proc/{pid}/comm").strip() + "]"
        group = next((label for label, rx in GROUP_RE if rx.search(raw)), "其他")
        self.cmds[key] = (raw, group)
        return self.cmds[key]

    def sample(self, roots):
        """roots: {pty_pid: (session_id, session_title)} for attributing processes to webcli sessions."""
        now = time.time()
        cores, mem_limit = self._limits()
        st = _kv(_read(f"{CG}/cpu.stat"))
        usage, periods, throttled = int(st.get("usage_usec", 0)), int(st.get("nr_periods", 0)), int(st.get("nr_throttled", 0))
        cpu_used = throttle = None
        if self.last:
            dt = now - self.last[0]
            cpu_used = max(0.0, (usage - self.last[1]) / 1e6 / dt)
            dp = periods - self.last[2]
            throttle = (throttled - self.last[3]) / dp * 100 if dp > 0 else 0.0
        self.last = (now, usage, periods, throttled)

        # per-process CPU since the previous sample
        parent, ticks_now, info = {}, {}, {}
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            stat = _read(f"/proc/{pid}/stat")
            if not stat:
                continue
            f = stat.rsplit(")", 1)[1].split()
            parent[pid] = int(f[1])
            start = int(f[19])
            ticks_now[pid] = (start, int(f[11]) + int(f[12]))
            info[pid] = (start, int(f[21]) * PAGE)
        dt = now - self.last_proc_time if self.last_proc_time else None
        rows = []
        for pid, (start, ticks) in ticks_now.items():
            prev = self.procs.get(pid)
            cpu = (ticks - prev[1]) / HZ / dt * 100 if dt and prev and prev[0] == start else 0.0
            cmd, group = self._cmd(pid, start)
            rows.append({"pid": pid, "cpu": cpu, "rss": info[pid][1], "cmd": cmd[:160], "group": group})
        self.procs = ticks_now
        self.last_proc_time = now
        self.cmds = {k: v for k, v in self.cmds.items() if ticks_now.get(k[0], (None,))[0] == k[1]}

        # webcli session owning each process (walk up to a PTY child)
        def owner(pid):
            for _ in range(64):
                if pid in roots:
                    return roots[pid]
                pid = parent.get(pid)
                if not pid:
                    return None
            return None

        groups = {}
        for r in rows:
            g = groups.setdefault(r["group"], {"name": r["group"], "cpu": 0.0, "rss": 0, "n": 0})
            g["cpu"] += r["cpu"]
            g["rss"] += r["rss"]
            g["n"] += 1
        top = sorted(rows, key=lambda r: (r["cpu"], r["rss"]), reverse=True)[:12]
        for r in top:
            o = owner(r["pid"])
            if o:
                r["session"], r["session_title"] = o
        return {
            "t": "stats",
            "time": now,
            "cpu": {"used": cpu_used, "limit": cores, "throttled": throttle, "pressure": _pressure("cpu")},
            "mem": {"used": int(_read(f"{CG}/memory.current").strip() or 0), "limit": mem_limit, "pressure": _pressure("memory")},
            "gpfs": self.gpfs.sample(roots),
            "procs": len(rows),
            "groups": sorted(groups.values(), key=lambda g: (g["cpu"], g["rss"]), reverse=True),
            "top": top,
        }
