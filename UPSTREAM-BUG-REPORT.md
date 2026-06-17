# Upstream bug report — rtw88 USB (RTL8811AU) wedges + hangs NetworkManager

A ready-to-send report for the in-kernel `rtw88` driver bug behind this repo.
**Nothing here is submitted automatically** — follow the steps below to send it.

---

## Where & how to submit

This is a bug in the **in-kernel `rtw88` driver** (`drivers/net/wireless/realtek/rtw88/`).
Two routes — Route 1 is the easy first stop, Route 2 is the canonical upstream channel.

### Route 1 — GitHub (easiest)
Larry Finger maintains an out-of-tree backport of the same code at
<https://github.com/lwfinger/rtw88> and is responsive.
1. Open a new issue: <https://github.com/lwfinger/rtw88/issues/new>
2. Paste the **report** below (GitHub renders the Markdown).
3. Drag‑drop an `incident-*.txt` from `logs/` (or a `dmesg` covering a wedge) into the issue.
4. Mention you're on the **in‑kernel** driver and ask whether the fix should go upstream; if so, do Route 2.

### Route 2 — kernel mailing list + bugzilla (the "proper" channel)
1. Get the *current* maintainers/lists from a kernel source tree (don't trust hardcoded addresses — they change):
   ```bash
   scripts/get_maintainer.pl -f drivers/net/wireless/realtek/rtw88/main.c
   ```
   At time of writing that resolves to roughly:
   - **Ping‑Ke Shih `<pkshih@realtek.com>`** — rtw88 maintainer
   - **`linux-wireless@vger.kernel.org`** — list (primary)
   - CC: **`netdev@vger.kernel.org`**, **`linux-kernel@vger.kernel.org`**
2. Send a **plain‑text** email (vger rejects HTML), `To:` maintainer + linux‑wireless, `Cc:` the rest.
   Use the **Subject** below. Don't top‑post; wrap ~75 columns; paste logs inline (no binary attachments).
3. Optionally also file at <https://bugzilla.kernel.org> → Product **Drivers**, Component
   **network-wireless**, and link the bug number in your email.

### Before you submit — capture fresh data
```bash
uname -a
grep PRETTY /etc/os-release
modinfo rtw88_8821au | head -n 5
lsusb | grep -i realtek ; lsusb -t            # note USB 2.0 vs 3.0
./netwatch.py monitor                         # leave running until a wedge -> logs/incident-*.txt
journalctl -k -b -1 | grep -iE 'rtw88|-110|blocked for more than'   # after the next reboot
```
Optional verbose driver logging before a repro (very chatty):
`echo 'options rtw88_core debug_mask=0xffffffff' | sudo tee /etc/modprobe.d/rtw88-debug.conf`
Redact MAC/BSSID/SSID from pasted logs if you wish — the report below already shows them redacted.

---

## The report (copy from here)

**Subject:** `rtw88: RTL8811AU (rtw88_8821au) USB adapter stops responding with -110 register timeouts; rtw_watch_dog_work pins the wiphy mutex and hangs NetworkManager (D state), also blocking shutdown`

**Hardware:** TP‑Link Archer T2U Nano, RTL8811AU, USB ID `2357:011e`, connected via **USB 2.0** (high‑speed — so this is *not* a USB‑3 2.4 GHz interference case).

**Kernel:** `6.17.0-35-generic` (Ubuntu 24.04 HWE / Linux Mint 22.2), x86_64.

**Driver (in‑kernel):** `rtw88_8821au` + `rtw88_usb` + `rtw88_8821a` + `rtw88_88xxa` + `rtw88_core`.

### Summary
After a few hours of normal operation the adapter stops acknowledging USB control
transfers — all register reads/writes fail with `-110` (`-ETIMEDOUT`). The periodic
`rtw_watch_dog_work` (running IQK / TX‑power tracking) performs **synchronous USB
register I/O while holding the wiphy mutex**, so it spins on the dead device and never
releases the lock. Consequences:

1. The Wi‑Fi link is dead until the USB device is re‑enumerated (reboot or replug).
2. NetworkManager — doing a routine `nl80211_dump_station` — blocks in uninterruptible
   sleep (`D`) for >122 s on that mutex. It (and `wpa_supplicant`) then cannot be killed
   even with `SIGKILL`, so **`systemd-shutdown` hangs** at poweroff/reboot.

### Frequency / trigger
Every ~3–5 hours under normal use. Strongly correlated with Wi‑Fi power‑save: it stops
happening when power‑save and rtw88 deep‑LPS are disabled (see workaround). Device is on
USB 2.0, ruling out USB‑3 RF interference.

### dmesg (representative; MAC/BSSID/SSID redacted)
```
wlanX: Ignore NSS change to invalid 4 in VHT opmode notif from <AP-BSSID>
rtw88_8821au 4-4:1.0: read register 0x4e failed with -110
rtw88_8821au 4-4:1.0: read register 0x60 failed with -110
rtw88_8821au 4-4:1.0: write register 0x4e failed with -110
rtw88_8821au 4-4:1.0: write 0x1000 len 196 failed: -110        <-- then repeats every ~2s
...
INFO: task NetworkManager:NNN blocked for more than 122 seconds.
task:NetworkManager  state:D  ... blocked on a mutex likely owned by kworker/u32:N
  Call Trace (the kworker holding the lock):
    rtw_usb_read / rtw_usb_read32                     [rtw88_usb]
    rtw8821a_iqk_tx_vdf_true / rtw8821a_iqk / rtw8821a_do_iqk   [rtw88_8821a]
    rtw88xxa_phy_pwrtrack                             [rtw88_88xxa]
    rtw8821a_pwr_track                                [rtw88_8821a]
    rtw_phy_dynamic_mechanism / rtw_watch_dog_work    [rtw88_core]
  Other workers blocked behind it:
    rtw_ops_flush [rtw88_core] <- cfg80211_wiphy_work <- nl80211_dump_station [cfg80211]
```
(Full `incident-*.txt` with complete stacks available on request / attached.)

### Impact at shutdown (journal)
```
NetworkManager.service: Killing process NNN (NetworkManager) with signal SIGKILL
NetworkManager.service: Killing process NNN (NetworkManager) with signal SIGKILL   # repeated — D state, won't die
wpa_supplicant.service:  Killing process NNN (wpa_supplicant) with signal SIGKILL
```

### Workaround that reliably avoids it
- `wifi.powersave = 2` (NetworkManager) / `iwconfig <iface> power off`
- `options rtw88_core disable_lps_deep=1`
- udev rule keeping the USB device's `power/control = on` (no autosuspend)

### Analysis / suspected root cause
The watchdog's IQK/power‑tracking path issues blocking USB register reads with no timeout
or error propagation, **while holding the driver/wiphy mutex**. When the device becomes
unresponsive (apparently provoked by an LPS/power‑save transition), every USB op returns
`-110` after the URB timeout, the worker live‑locks the wiphy, and all of
mac80211/cfg80211/userspace queues behind it in `D`. A device that has stopped answering
should not be able to pin a userspace task uninterruptibly for minutes, nor block shutdown.

### Suggested directions (for discussion)
- Detect a `-110` storm and abort the watchdog iteration instead of continuing IQK/pwrtrack.
- Skip IQK / `pwr_track` on USB devices, or gate them on a "device responsive" check.
- On repeated `-110`, trigger a device reset / `ieee80211_restart_hw` / surprise‑removal
  path rather than spinning under the lock.
- Consider disabling LPS‑deep by default for USB adapters — cf. the earlier series
  *"rtw88: disable powersave modes for USB devices"*
  (<https://lkml.rescloud.iu.edu/2206.1/03804.html>), and the LPS/ASPM freeze report
  (<https://lkml.iu.edu/hypermail/linux/kernel/2603.1/14597.html>).

### Willing to
Provide full incident dumps, enable `debug_mask`, and test patches.

---

*Generated as part of <https://github.com/fschutt/rtw88-usb-wifi-watchdog>, which also
contains a monitor that captures the `incident-*.txt` referenced above.*
