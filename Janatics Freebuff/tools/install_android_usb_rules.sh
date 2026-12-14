#!/bin/sh
# Give the phone USB read/write access on the UNO Q so adb can see it.
# Without this, adb says: "no permissions (user arduino is not in the plugdev group)".
#
# Run on the board (docker is used because the arduino user has no sudo):
#   sh tools/install_android_usb_rules.sh
#
# After this, unplug and plug the phone, then tap "Allow USB debugging".

set -e
here=$(cd "$(dirname "$0")" && pwd)
rules="$here/51-android.rules"
[ -f "$rules" ] || { echo "missing $rules"; exit 1; }

# 1. Keep the rule for every future plug (0e8d = MediaTek phone, 18d1 = Google/ADB).
docker run --rm --privileged \
    -v /etc/udev/rules.d:/rules \
    -v "$rules":/src.rules:ro \
    alpine sh -c 'cp /src.rules /rules/51-android.rules && chmod 644 /rules/51-android.rules'

# 2. Fix the phone that is plugged in now. udev applies the rule only on the next plug.
for dev in /sys/bus/usb/devices/*; do
    [ -f "$dev/idVendor" ] || continue
    vendor=$(cat "$dev/idVendor" 2>/dev/null)
    case "$vendor" in 0e8d|18d1) ;; *) continue ;; esac
    bus=$(cat "$dev/busnum" 2>/dev/null)
    num=$(cat "$dev/devnum" 2>/dev/null)
    [ -n "$bus" ] && [ -n "$num" ] || continue
    node=$(printf '/dev/bus/usb/%03d/%03d' "$bus" "$num")
    if docker run --rm --privileged -v /dev/bus/usb:/dev/bus/usb alpine \
            sh -c "chmod 666 $node" 2>/dev/null; then
        echo "fixed $node (USB $vendor)"
    fi
done

echo "Done. If adb still says unauthorized, unplug and plug the phone,"
echo "then tap Allow on the phone."
