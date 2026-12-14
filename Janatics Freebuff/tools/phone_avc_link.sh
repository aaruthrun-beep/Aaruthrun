#!/bin/sh
# Keep the phone AVC stream reachable on 127.0.0.1:8899 on the UNO Q.
# The phone is on the USB cable. adb makes a bridge from the board port
# 8899 to the phone port 8899. This loop makes that bridge again when the
# cable is unplugged, the phone sleeps, or the app restarts.
#
# Run on the board:
#   nohup sh ~/janatics/tools/phone_avc_link.sh > ~/janatics/logs/phone_avc_link.log 2>&1 &
#
# Needs: USB permission for the phone (see tools/install_android_usb_rules.sh)
#        and one "Allow USB debugging" tap on the phone.

PORT=8899

find_adb() {
    if command -v adb >/dev/null 2>&1; then
        command -v adb
        return
    fi
    for c in /home/arduino/.arduino15/internal/arduino_adb_*/adb \
             /usr/lib/android-sdk/platform-tools/adb \
             /opt/android-sdk/platform-tools/adb; do
        [ -x "$c" ] && { echo "$c"; return; }
    done
}

ADB=$(find_adb)
if [ -z "$ADB" ]; then
    echo "phone_avc_link: no adb found"
    exit 1
fi
echo "phone_avc_link: adb = $ADB"

last=""
log() {
    [ "$1" = "$last" ] || { echo "$(date +%H:%M:%S) $1"; last="$1"; }
}

while :; do
    if ! "$ADB" get-state >/dev/null 2>&1; then
        "$ADB" start-server >/dev/null 2>&1
        sleep 2
    fi

    state=$("$ADB" get-state 2>&1 | head -1)
    if [ "$state" != "device" ]; then
        case "$state" in
            *unauthorized*) log "phone unauthorized: tap Allow on the phone" ;;
            *"no permissions"*) log "phone USB permission missing: run tools/install_android_usb_rules.sh" ;;
            *) log "phone not ready: $state" ;;
        esac
        sleep 5
        continue
    fi

    if ! "$ADB" forward --list 2>/dev/null | grep -q "tcp:$PORT"; then
        out=$("$ADB" forward "tcp:$PORT" "tcp:$PORT" 2>&1)
        if [ -z "$out" ]; then
            log "forward tcp:$PORT ready"
        else
            log "forward failed: $out"
        fi
    fi
    sleep 5
done
