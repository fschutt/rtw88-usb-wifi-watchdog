#!/usr/bin/env bash
#
# install-fixes.sh — stop a Realtek rtw88 USB WiFi dongle from wedging.
#
# Root cause (see README.md): WiFi power-save + rtw88 "deep LPS" make rtw88 USB
# adapters (RTL8811AU/8821AU/8812AU/...) stop answering on the USB bus after a
# few hours (kernel: "register ... failed with -110"). That wedges
# NetworkManager in uninterruptible sleep, killing connectivity AND blocking
# clean shutdown.
#
# This script (run with sudo) disables those power-saving paths. It is
# idempotent and backs up anything it touches. Review it before running.
#
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Please run with sudo:  sudo bash $0" >&2
    exit 1
fi

SELFDIR="$(cd "$(dirname "$0")" && pwd)"
TS="$(date +%Y%m%d-%H%M%S)"
BK="/var/backups/wlan-fix-$TS"
mkdir -p "$BK"
echo ">> backups go to $BK"

# --- detect the wireless interface and its USB device ----------------------
IFACE=""
for d in /sys/class/net/*; do
    if [ -d "$d/wireless" ] || [ -e "$d/phy80211" ]; then IFACE="$(basename "$d")"; break; fi
done
[ -n "$IFACE" ] || { echo "!! no wireless interface found" >&2; exit 1; }

USBDIR="$(readlink -f "/sys/class/net/$IFACE/device" 2>/dev/null || true)"
while [ -n "$USBDIR" ] && [ "$USBDIR" != "/" ] && [ ! -e "$USBDIR/idVendor" ]; do
    USBDIR="$(dirname "$USBDIR")"
done
VID="$(cat "$USBDIR/idVendor" 2>/dev/null || echo 2357)"
PID="$(cat "$USBDIR/idProduct" 2>/dev/null || echo 011e)"
echo ">> interface=$IFACE  usb=$(basename "${USBDIR:-?}")  id=$VID:$PID"

backup() { [ -e "$1" ] && cp -a "$1" "$BK/" && echo "   backed up $1"; return 0; }

# --- 1) NetworkManager: disable wifi power-save ----------------------------
# Many distros ship /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf
# with wifi.powersave=3 (ENABLE). conf.d is read alphabetically; a "zz-" file wins.
NM_CONF="/etc/NetworkManager/conf.d/zz-wifi-powersave-off.conf"
backup "$NM_CONF"
cat > "$NM_CONF" <<'EOF'
# Added by rtw88-usb-wifi-watchdog/install-fixes.sh
# 2 = disable power save. rtw88 USB dongles wedge when power save is on.
[connection]
wifi.powersave = 2
EOF
echo ">> wrote $NM_CONF"

# --- 2) rtw88: disable deep link power save --------------------------------
MOD_CONF="/etc/modprobe.d/rtw88-stability.conf"
backup "$MOD_CONF"
cat > "$MOD_CONF" <<'EOF'
# Added by rtw88-usb-wifi-watchdog/install-fixes.sh
# Disable rtw88 "deep" link power save: it causes USB register timeouts
# (-110) and uninterruptible-sleep stalls on RTL88x1AU USB adapters.
options rtw88_core disable_lps_deep=1
EOF
echo ">> wrote $MOD_CONF"

# --- 3) udev: keep the dongle powered (no USB autosuspend) -----------------
UDEV_RULE="/etc/udev/rules.d/70-rtw88-usb-no-autosuspend.rules"
backup "$UDEV_RULE"
cat > "$UDEV_RULE" <<EOF
# Added by rtw88-usb-wifi-watchdog/install-fixes.sh
# Keep the WiFi dongle powered; do not runtime-suspend it.
ACTION=="add", SUBSYSTEM=="usb", ATTR{idVendor}=="$VID", ATTR{idProduct}=="$PID", TEST=="power/control", ATTR{power/control}="on"
EOF
echo ">> wrote $UDEV_RULE"

# --- apply what we safely can right now (no reboot) ------------------------
echo ">> applying live settings..."
udevadm control --reload-rules 2>/dev/null || true
[ -n "${USBDIR:-}" ] && [ -w "$USBDIR/power/control" ] && echo on > "$USBDIR/power/control" || true

# turn off mac80211 power save on the live interface (instant effect)
if command -v iwconfig >/dev/null 2>&1; then
    iwconfig "$IFACE" power off 2>/dev/null && echo "   iwconfig: power management OFF" || \
        echo "   (iwconfig power off not applied; will take effect via NM/reboot)"
fi

# persist power-save off on the active connection too, and reload NM config
ACTIVE_CON="$(nmcli -t -f NAME,DEVICE connection show --active 2>/dev/null \
              | awk -F: -v ifc="$IFACE" '$2==ifc{print $1; exit}')"
if [ -n "${ACTIVE_CON:-}" ]; then
    nmcli connection modify "$ACTIVE_CON" 802-11-wireless.powersave 2 2>/dev/null \
        && echo "   NM connection '$ACTIVE_CON' powersave=2 (disabled)" || true
fi
nmcli general reload conf 2>/dev/null || systemctl reload NetworkManager 2>/dev/null || true

cat <<EOF

================================ DONE ================================
Live now:   wifi power-save disabled, USB autosuspend pinned off.
On reboot:  rtw88 deep-LPS disabled (modprobe option) — the last piece.

  -> A reboot is recommended to load rtw88 with disable_lps_deep=1.
     (Or, to apply without reboot, reload the driver — drops wifi briefly:
        sudo modprobe -r rtw88_8821au rtw88_usb rtw88_8821a rtw88_88xxa rtw88_core
        sudo modprobe rtw88_8821au )

Verify:
  iwconfig $IFACE | grep -i 'Power Management'              # expect: off
  cat /sys/module/rtw88_core/parameters/disable_lps_deep    # expect: Y (after reboot)
  $SELFDIR/netwatch.py status

Backups: $BK
Revert:  sudo bash $SELFDIR/uninstall-fixes.sh
======================================================================
EOF
