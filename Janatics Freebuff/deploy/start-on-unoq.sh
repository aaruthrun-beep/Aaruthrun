#!/usr/bin/env bash
# Start the JANATICS HMI + the 7-axis GRBL bridge on the UNO Q.
# Installed at /home/arduino/janatics/start.sh and run at boot from cron
# (@reboot). Safe to re-run: it never starts a second copy.
#
#   start.sh             start whatever is not running
#   start.sh --restart   stop both, then start them on the current code
#
# Services are detected by listening port, not by process name. A PID file is
# only trusted while that process still runs a command from this tree, so a
# stale file after a reboot cannot make us kill an unrelated process with a
# reused PID.
set -u

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"                     # both services then share this cwd (see kill_pidfile)
LOG="$ROOT/logs"
mkdir -p "$LOG"

export PATH="$HOME/.local/bin:$PATH"
export PYTHONUNBUFFERED=1
export MODE="${MODE:-real}"

listening() { ss -ltn 2>/dev/null | grep -qF -- "$1"; }

kill_pidfile() {
  [ -f "$1" ] || return 0
  local pid
  pid="$(cat "$1" 2>/dev/null || true)"
  rm -f "$1"
  [ -n "$pid" ] || return 0
  # Trust the pid only while it names this tree, in its command line (the
  # bridge uses an absolute path) or in its working directory (the HMI runs
  # `python3 -m uvicorn backend.main:app`, so its argv has no path at all).
  if ! tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -qF -- "$ROOT" \
     && [ "$(readlink "/proc/$pid/cwd" 2>/dev/null)" != "$ROOT" ]; then
    return 0
  fi
  kill "$pid" 2>/dev/null || return 0
  for _ in 1 2 3; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 1
  done
  kill -9 "$pid" 2>/dev/null || true
}

# The HMI is found by its working directory, not by the pid file: the file is
# lost when the backend is started by hand, and then --restart silently left
# the old code running (two backends also fight over the serial port).
stop_hmi() {
  for pid in $(pgrep -f "uvicorn backend.main:app" 2>/dev/null); do
    [ "$(readlink "/proc/$pid/cwd" 2>/dev/null)" = "$ROOT" ] || continue
    kill "$pid" 2>/dev/null || continue
    for _ in 1 2 3 4 5; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 1
    done
    kill -9 "$pid" 2>/dev/null || true
    echo "hmi stopped pid=$pid"
  done
  rm -f "$LOG/hmi.pid"
}

if [ "${1:-}" = "--restart" ]; then
  kill_pidfile "$LOG/bridge.pid"
  stop_hmi
fi

# --- 7-axis stepper bridge (GRBL over TCP -> Mega serial / UNO Q MCU) ------
if listening ":8890"; then
  echo "bridge already running"
else
  kill_pidfile "$LOG/bridge.pid"
  # `--mcu router` on purpose. In `auto` the bridge probes every serial port at
  # 115200 to look for a mega6 board, and on this cell the only other port is
  # the Marlin adapter: that probe changes the speed of the port the HMI uses,
  # so Marlin answered with garbage and the HMI dropped the link every few
  # seconds. The steppers here run on the UNO Q MCU, so probe nothing.
  nohup python3 "$ROOT/bridge/unoq_motion_bridge.py" \
      --host 127.0.0.1 --port 8890 \
      --mcu "${MCU:-router}" \
      --serial "${MEGA_SERIAL:-auto}" \
      --baud "${MEGA_BAUD:-115200}" \
      --steps-per-unit "${STEPS_PER_UNIT:-80,80,80,80,80,80,80}" \
      >>"$LOG/bridge.log" 2>&1 &
  echo $! >"$LOG/bridge.pid"
  echo "bridge started pid=$!"
fi

sleep 1

# --- phone AVC link (USB cable -> 127.0.0.1:8899 for the vision driver) ---
# The phone sends H.264 on its own port 8899. adb makes the bridge to the
# board. This loop rebuilds the bridge after a replug, a phone sleep or an app
# restart, and says why when it cannot (unauthorized / no USB permission).
if pgrep -f "tools/phone_avc_link.sh" >/dev/null 2>&1; then
  echo "phone avc link already running"
else
  nohup sh "$ROOT/tools/phone_avc_link.sh" >>"$LOG/phone_avc_link.log" 2>&1 &
  echo $! >"$LOG/phone_avc_link.pid"
  echo "phone avc link started pid=$!"
fi

# --- HMI backend (serves the built React HMI + WebSocket) -----------------
# A second backend that lost the race for :8000 keeps its own GRBL connection
# and steals serial lines from the one the browser talks to, so kill it first.
for pid in $(pgrep -f "uvicorn backend.main:app" 2>/dev/null); do
  if ! ss -ltnp 2>/dev/null | grep -q "pid=$pid,"; then
    kill -9 "$pid" 2>/dev/null && echo "killed stale hmi pid=$pid"
  fi
done

if listening ":8000"; then
  echo "hmi already running"
else
  kill_pidfile "$LOG/hmi.pid"
  nohup python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8000 \
      >>"$LOG/hmi.log" 2>&1 &
  echo $! >"$LOG/hmi.pid"
  echo "hmi started pid=$!"
fi
