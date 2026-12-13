#!/usr/bin/env bash
# Deploy the JANATICS HMI to a UNO Q that is reachable over SSH (no adb needed).
#
#   ./deploy/redeploy-ssh.sh [host] [--test] [--flash]
#
# host defaults to 10.123.4.128 (user arduino, key auth).  --test also switches
# relay_1 on and sets pwm_1 to 50 % through the HTTP API after the restart.
#
# What it does: backs up ~/janatics, pushes bridge + firmware + backend +
# recipes + frontend/dist, restarts the service, then prints /health and the
# relay/PWM outputs.  It never touches the Mega.
#
# FIRMWARE: by default nothing is compiled or flashed.  --flash is the only way
# to compile and upload firmware/unoq6 to the UNO Q MCU, and it never uploads
# anything to the Mega.
set -euo pipefail

HOST=10.123.4.128
TEST=0
FLASH=0
for a in "$@"; do
  case "$a" in
    --test) TEST=1 ;;
    --flash) FLASH=1 ;;
    *) HOST="$a" ;;
  esac
done

USER_NAME=arduino
TARGET=/home/arduino/janatics
ROOT="$(cd "$(dirname "$0")/.." && pwd)"          # "Janatics Freebuff"
HMI_ROOT="${HMI_ROOT:-$(cd "$ROOT/.." && pwd)}"    # JANATICS
PAYLOAD="$TEMP/janatics-ssh.tgz"
[ -n "${TEMP:-}" ] || PAYLOAD="/tmp/janatics-ssh.tgz"

# Windows ping exits 0 on "Destination host unreachable", so test the SSH port.
timeout 6 bash -c "echo > /dev/tcp/$HOST/22" 2>/dev/null \
  || { echo "ERROR: $HOST port 22 does not answer. Board offline or on another address?" >&2; exit 1; }

SSH=(ssh -4 -o ConnectTimeout=10 -o ServerAliveInterval=15 "$USER_NAME@$HOST")
SCP=(scp -4 -o ConnectTimeout=10)

echo "== board check"
"${SSH[@]}" 'hostname; python3 -V; ss -ltn | grep -E ":(8000|8890)" || true'

echo "== pack"
rm -f "$PAYLOAD"
tar --force-local -czf "$PAYLOAD" \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' --exclude='*.log' \
    -C "$ROOT" bridge firmware deploy \
    -C "$HMI_ROOT" backend recipes frontend/dist

echo "== back up the running copy"
"${SSH[@]}" "set -e; B=$TARGET/backups/pre-redeploy-\$(date +%Y%m%d-%H%M%S); mkdir -p \$B; \
  tar -czf \$B/pre.tgz -C $TARGET backend recipes frontend firmware bridge 2>/dev/null || true; \
  echo backup: \$B/pre.tgz"

echo "== upload + extract"
"${SCP[@]}" "$(cygpath -w "$PAYLOAD" 2>/dev/null || echo "$PAYLOAD")" "$USER_NAME@$HOST:$TARGET/payload.tgz"
"${SSH[@]}" "tar -xzf $TARGET/payload.tgz -C $TARGET && rm -f $TARGET/payload.tgz && \
  echo extracted; grep -c 'N_RELAY 8' $TARGET/firmware/unoq6/unoq6.ino || true"

if [ "$FLASH" = 1 ]; then
  echo "== flash UNO Q sketch (compile on the board; Mega is not touched)"
  "${SSH[@]}" 'cd /home/arduino/janatics/firmware/unoq6 && \
    arduino-cli compile --fqbn arduino:zephyr:unoq . && \
    arduino-cli upload  --fqbn arduino:zephyr:unoq .'
else
  echo "== firmware: not touched (use --flash to upload the UNO Q sketch)"
fi

echo "== restart the service"
# start.sh --restart cannot stop the HMI (pid cmdline has no $ROOT), so free :8000.
"${SSH[@]}" "for p in \$(ss -ltnp 2>/dev/null | grep ':8000' | grep -o 'pid=[0-9]*' | cut -d= -f2); \
    do kill \$p; done; sleep 2; /bin/bash $TARGET/start.sh; sleep 6; \
  curl -s -m 5 -o /dev/null -w 'health http %{http_code}\n' http://127.0.0.1:8000/health"

echo "== configured outputs"
"${SSH[@]}" "curl -s -m 5 http://127.0.0.1:8000/config | tr ',' '\n' | grep -E 'relay_|pwm_' | head -20"

if [ "$TEST" = 1 ]; then
  echo "== relay_1 on, pwm_1 50 %"
  "${SSH[@]}" "curl -s -m 5 -X POST http://127.0.0.1:8000/manual/output \
      -H 'Content-Type: application/json' -d '{\"output\":\"relay_1\",\"state\":true}'; echo; \
    curl -s -m 5 -X POST http://127.0.0.1:8000/manual/output \
      -H 'Content-Type: application/json' -d '{\"output\":\"pwm_1\",\"level\":50}'; echo"
fi

echo "Done."
