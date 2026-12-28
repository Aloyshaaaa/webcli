#!/usr/bin/env python3
"""Isolated test for webcli fold-to-kill behavior (never touches port 7788 or live sessions)."""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def api(base, path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as f:
            st = f.read().rsplit(")", 1)[1].split()[0]
        return st != "Z"
    except OSError:
        return False


def wait_until(pred, timeout=8.0, interval=0.15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def main():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="webcli-fold-") as td:
        state_path = os.path.join(td, "state.json")
        env = os.environ.copy()
        env["WEBCLI_STATE"] = state_path
        env["WEBCLI_ROOT"] = os.path.realpath(td)
        srv = subprocess.Popen(
            [sys.executable, "-I", os.path.join(here, "server.py"), "--port", str(port)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            assert wait_until(lambda: _ping(base), timeout=10), "test webcli server failed to start"

            # Session A (unfolded control): must remain alive throughout.
            pid_a_file = os.path.join(td, "a.pid")
            sa = api(base, "/api/sessions", "POST", {
                "kind": "shell", "cwd": td, "name": "keep-open",
                "args": f"-c 'sleep 120 & echo $! > {pid_a_file}; wait'",
            })

            # Session B (to be folded): spawns both a normal child and a setsid-detached child agent.
            pid_b1 = os.path.join(td, "b1.pid")
            pid_b2 = os.path.join(td, "b2.pid")
            sb = api(base, "/api/sessions", "POST", {
                "kind": "shell", "cwd": td, "name": "fold-me",
                "args": (
                    f"-c 'sleep 120 & echo $! > {pid_b1}; "
                    f"setsid bash -c \"echo \\$\\$ > {pid_b2}; exec sleep 120\" </dev/null >/dev/null 2>&1 & "
                    f"wait'"
                ),
            })

            assert wait_until(
                lambda: all(os.path.exists(p) and os.path.getsize(p) > 0 for p in (pid_a_file, pid_b1, pid_b2)),
                timeout=8,
            ), "child pids not written"

            pa = int(open(pid_a_file).read().strip())
            pb1 = int(open(pid_b1).read().strip())
            pb2 = int(open(pid_b2).read().strip())
            assert alive(pa) and alive(pb1) and alive(pb2), f"expected all alive: {pa}, {pb1}, {pb2}"

            # Fold Session B -> must kill Session B AND both spawned children, without touching Session A.
            resp = api(base, "/api/fold", "POST", {
                "kind": "shell", "id": f"s:{sb['id']}", "folded": True, "session_id": sb["id"],
            })
            assert sb["id"] in resp.get("killed", []), f"expected {sb['id']} in killed: {resp}"

            assert wait_until(lambda: not alive(pb1) and not alive(pb2), timeout=6), (
                f"spawned children survived fold: pb1={alive(pb1)} pb2={alive(pb2)}"
            )
            assert wait_until(
                lambda: all(s["id"] != sb["id"] for s in api(base, "/api/sessions")["sessions"]),
                timeout=6,
            ), "folded session still in /api/sessions"

            # Verify Session A (unfolded) is still alive and untouched!
            assert alive(pa), "unfolded control session child died!"
            live_ids = [s["id"] for s in api(base, "/api/sessions")["sessions"] if s["alive"]]
            assert sa["id"] in live_ids, f"unfolded control session missing: {live_ids}"

            print(f"PASS: fold killed session {sb['id']} + normal child {pb1} + setsid child {pb2}; kept unfolded {sa['id']} ({pa}) alive")
        finally:
            srv.send_signal(signal.SIGTERM)
            try:
                srv.wait(timeout=5)
            except subprocess.TimeoutExpired:
                srv.kill()


def _ping(base):
    try:
        api(base, "/api/meta")
        return True
    except Exception:
        return False


if __name__ == "__main__":
    main()
