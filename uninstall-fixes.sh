#!/usr/bin/env bash
# Revert the changes made by install-fixes.sh.
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo: sudo bash $0" >&2; exit 1; fi

for f in /etc/NetworkManager/conf.d/zz-wifi-powersave-off.conf \
         /etc/modprobe.d/rtw88-stability.conf \
         /etc/udev/rules.d/70-rtw88-usb-no-autosuspend.rules; do
    if [ -e "$f" ]; then rm -f "$f" && echo "removed $f"; fi
done

udevadm control --reload-rules 2>/dev/null || true
nmcli general reload conf 2>/dev/null || systemctl reload NetworkManager 2>/dev/null || true
echo "Reverted. Reboot to fully restore the previous rtw88 module options."
echo "Note: per-connection powersave was set to 2; reset with:"
echo "  nmcli connection modify <name> 802-11-wireless.powersave 0"
