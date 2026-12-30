#!/usr/bin/env bash
# webcli control: ./webcli.sh start|stop|restart|status
# Serves on 127.0.0.1:7788 by default; optional overrides live in ./.env (see .env.example).
set -euo pipefail
DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
if [[ -f "$DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$DIR/.env"
  set +a
fi

HOST="${WEBCLI_HOST:-127.0.0.1}"
PORT="${WEBCLI_PORT:-7788}"
PIDFILE="$DIR/logs/webcli.pid"
LOG="$DIR/logs/webcli.log"
mkdir -p "$DIR/logs"

running() {
  [[ -f $PIDFILE ]] || return 1
  local p
  p="$(cat "$PIDFILE" 2>/dev/null || true)"
  [[ -n "$p" && "$p" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$p" 2>/dev/null || return 1
  if [[ -r "/proc/$p/cmdline" ]]; then
    tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -Fq "$DIR/server.py" || return 1
  fi
  return 0
}

start() {
  if running; then echo "already running (pid $(cat "$PIDFILE")) on $HOST:$PORT"; return; fi
  cd "${WEBCLI_ROOT:-$HOME}"
  setsid nohup python3 -I "$DIR/server.py" --host "$HOST" --port "$PORT" >>"$LOG" 2>&1 </dev/null &
  echo $! >"$PIDFILE"
  for _ in $(seq 20); do
    (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null && { echo "started pid $(cat "$PIDFILE") on $HOST:$PORT"; return; }
    sleep 0.25
  done
  echo "failed to start, see $LOG" >&2; tail -20 "$LOG" >&2; exit 1
}

stop() {
  if running; then kill "$(cat "$PIDFILE")"; sleep 1; echo stopped; else echo "not running"; fi
  rm -f "$PIDFILE"
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) if running; then echo "running pid $(cat "$PIDFILE") on $HOST:$PORT"; else echo "not running"; fi ;;
  *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
