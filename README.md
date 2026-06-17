# rtw88-usb-wifi-watchdog

**Fix for Realtek `rtw88` USB Wi‑Fi adapters that disconnect, freeze, or die every few hours on Linux — plus a small dependency‑free Python tool to monitor the link and auto‑recover it without rebooting.**

Originally diagnosed on a **TP‑Link Archer T2U Nano (RTL8811AU)** running **Linux Mint 22.2 / Ubuntu 24.04, kernel 6.17**, in‑kernel driver **`rtw88_8821au`** — but the fix applies to the whole rtw88 USB family (RTL8811AU / 8821AU / 8812AU / 8814AU / 8822BU / 8822CU …).

---

## Symptoms — is this you?

- Wi‑Fi works right after boot, then **drops/disconnects every 3–5 hours**, or is **dead in the morning**; the **only thing that fixes it is a reboot** (or replugging the adapter).
- The adapter still shows **"connected" but there's no internet** — "can't reach the API", DNS fails, pings time out.
- `dmesg` / `journalctl -k` shows this, repeating every couple of seconds:
  ```
  rtw88_8821au 4-4:1.0: read register 0x4e failed with -110
  rtw88_8821au 4-4:1.0: write 0x1000 len 196 failed: -110
  ```
  (`-110` = `-ETIMEDOUT`: the USB device stopped answering.)
- A kernel **hung‑task / "blocked for more than 122 seconds"** trace mentioning
  `rtw_watch_dog_work`, `rtw8821a_iqk`, `rtw88xxa_phy_pwrtrack`, `rtw_usb_read`:
  ```
  INFO: task NetworkManager:927 blocked for more than 122 seconds.
  task:NetworkManager  state:D  ... blocked on a mutex likely owned by kworker
  ```
- **Shutdown / reboot hangs** — "*A stop job is running for …*", systemd sits there, and the journal shows repeated
  `Killing process NNN (NetworkManager) with signal SIGKILL` / `(wpa_supplicant) … SIGKILL`.

If several of those match, you're in the right place. **The WiFi crash and the shutdown hang are the same bug.**

---

## TL;DR — the fix

The trigger is **Wi‑Fi power management**. Disable it in three places. Easiest:

```bash
git clone https://github.com/fschutt/rtw88-usb-wifi-watchdog.git
cd rtw88-usb-wifi-watchdog
sudo bash install-fixes.sh
sudo reboot          # loads the driver with deep-LPS disabled
```

`install-fixes.sh` auto‑detects your adapter, **backs up** anything it changes (to `/var/backups/`), and is safe to re‑run. To undo: `sudo bash uninstall-fixes.sh`.

### …or do it by hand

**1. Disable NetworkManager Wi‑Fi power‑save** — create `/etc/NetworkManager/conf.d/zz-wifi-powersave-off.conf`:
```ini
[connection]
wifi.powersave = 2
```
> Many distros ship `default-wifi-powersave-on.conf` with `wifi.powersave = 3` (enable). `conf.d` is read alphabetically, so a `zz-` file wins.

**2. Disable rtw88 "deep" link power‑save** — create `/etc/modprobe.d/rtw88-stability.conf`:
```
options rtw88_core disable_lps_deep=1
```

**3. Stop USB autosuspend on the adapter** — create `/etc/udev/rules.d/70-rtw88-usb-no-autosuspend.rules`
(replace the IDs with yours from `lsusb`; `2357:011e` is the Archer T2U Nano):
```
ACTION=="add", SUBSYSTEM=="usb", ATTR{idVendor}=="2357", ATTR{idProduct}=="011e", TEST=="power/control", ATTR{power/control}="on"
```

Apply now without rebooting (power‑save part) and verify:
```bash
sudo iwconfig <iface> power off        # e.g. wlx..., wlan0
sudo udevadm control --reload-rules
sudo systemctl reload NetworkManager
# then reboot to load disable_lps_deep, or reload the module:
sudo modprobe -r rtw88_8821au rtw88_usb rtw88_8821a rtw88_88xxa rtw88_core && sudo modprobe rtw88_8821au
```

### Verify it took

```bash
iwconfig <iface> | grep -i 'Power Management'           # want: Power Management:off
cat /sys/module/rtw88_core/parameters/disable_lps_deep  # want: Y   (after reboot/reload)
./netwatch.py status
```

---

## The tool: `netwatch.py`

Pure Python **stdlib, no dependencies**. Watches the link, logs everything, and captures a full diagnostic dump the moment it wedges — so you can prove the fix worked (or file a good bug report).

```bash
./netwatch.py status                 # one-line health check
./netwatch.py snapshot               # full diagnostic dump -> logs/snapshot-*.txt
./netwatch.py monitor                # continuous loop -> logs/ (observe only)
./netwatch.py monitor --recover      # also auto-recover on wedge (needs sudo/root)
./run-monitor.sh                     # convenience launcher (observe only)
```

Example `status` line:
```
wlx...  oper=up carrier=1  link=60 lvl=-50dBm  pm=off  rate=433.3 Mb/s  NM=connected
        online=True (gw=True 1.1.1.1=True dns=True https=204)  kerr=0 wedge=0
```

Each sample records signal/level, **power‑management state**, USB power state, NetworkManager state, connectivity (gateway / `1.1.1.1` / DNS / HTTPS) and **new rtw88 kernel errors**. On a wedge it writes `logs/incident-<time>.txt` with `dmesg`, `nmcli`, `iwconfig`, USB tree, etc.

### Run it at boot with auto‑recovery (optional safety net)

`--recover` re‑enumerates the USB device (unbind/bind — like a virtual replug), restoring the link in seconds **without a reboot**. Install it as a root service:

```bash
sudo mkdir -p /opt/wlan-watchdog && sudo cp -r . /opt/wlan-watchdog
sudo cp /opt/wlan-watchdog/systemd/wlan-watchdog.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wlan-watchdog.service
journalctl -u wlan-watchdog.service -f
```

---

## Root cause (the deep dive)

The in‑kernel `rtw88` driver runs a **periodic watchdog** (`rtw_watch_dog_work`) that does **IQ calibration / TX‑power tracking** (`rtw8821a_iqk`, `rtw88xxa_phy_pwrtrack`). On USB adapters those routines do **synchronous USB register reads** while holding the `wiphy` mutex.

When the dongle stops responding on the bus (returns `-110`/`-ETIMEDOUT` — provoked by power‑save / deep‑LPS transitions, and made worse by USB‑3 RF noise), the watchdog worker **spins on failing USB I/O while still holding that mutex**. Every other wifi operation queues behind it. NetworkManager, calling `nl80211_dump_station` to poll signal strength, blocks in **`D` (uninterruptible sleep)** for minutes:

```
INFO: task NetworkManager:927 blocked for more than 122 seconds.
task:NetworkManager state:D  ... blocked on a mutex likely owned by kworker/u32:2
        kworker: rtw_watch_dog_work → rtw8821a_pwr_track → rtw8821a_do_iqk → rtw_usb_read
```

Consequences:
1. **Network is dead** until USB re‑enumeration (reboot or replug).
2. **Shutdown hangs.** A task in `D` state **cannot be killed even by `SIGKILL`** until the kernel I/O unwinds — so `systemd-shutdown` waits on NetworkManager/wpa_supplicant and you see them `SIGKILL`ed repeatedly:
   ```
   NetworkManager.service: Killing process 927 (NetworkManager) with signal SIGKILL
   NetworkManager.service: Killing process 927 (NetworkManager) with signal SIGKILL   # again
   ```

Disabling power‑save + deep‑LPS removes the trigger, so the device never wedges, so neither symptom occurs.

---

## Can this be fixed "properly"? Reporting upstream

Workarounds vs. a real fix — the full picture:

- **Config workaround (this repo):** reliable, works on the *current* kernel, no recompile. This is the recommended fix today.
- **Auto‑recovery (`--recover`):** turns "dead until reboot" into a few‑second blip.
- **Hardware:** see below — sometimes genuinely curative.
- **A real upstream fix is warranted.** The device wedging may be firmware/power‑management‑level, but the driver doing **unbounded USB register I/O in the watchdog while holding the `wiphy` lock — hanging userspace in `D` state for minutes and blocking shutdown — is a driver robustness bug.** A good fix would bound/timeout those reads, skip IQK/pwrtrack on an unresponsive device, and trigger a USB reset / `ieee80211_restart_hw` on a `-110` storm instead of stalling. An `incident-*.txt` from this tool is exactly the data the rtw88 maintainers need. Report to the **linux‑wireless** mailing list / the rtw88 maintainers (`MAINTAINERS` → "REALTEK WIRELESS DRIVER (rtw88)"). **A ready‑to‑send report with full submission instructions is in [UPSTREAM-BUG-REPORT.md](UPSTREAM-BUG-REPORT.md).**
- **Newer kernel:** *might* help if a relevant patch lands, but it is not a guaranteed fix and is not the primary lever.

PRs welcome — especially a tested kernel patch.

## Hardware mitigations (cheap and often effective)

- Plug the adapter into a **USB 2.0 port**, not USB 3.0 — **USB 3.0 emits broadband noise around 2.4 GHz** and desensitizes 2.4 GHz Wi‑Fi. (Intel even documents this.)
- Use a **short USB extension cable** to get the dongle away from the case/USB‑3 ports.
- Try a **powered USB hub** so the adapter isn't starved for current.
- On dual‑band routers, band‑steering can cause extra reconnects; pinning the adapter to one band/BSSID reduces churn.

## Not your exact chipset?

The same power‑save fix helps across rtw88 USB (8811au/8821au/8812au/8814au/8822bu/8822cu). Steps 1–3 are generic; just put **your** `lsusb` `idVendor:idProduct` in the udev rule. For non‑rtw88 Realtek USB chips (e.g. rtl8188eus/8192eu/8821cu on out‑of‑tree drivers) the power‑save idea still applies, but module/param names differ. On kernels **6.14+** the in‑kernel `rtw88` driver is recommended over the deprecated out‑of‑tree `morrownr/8821au`.

---

## Background reading & sources

- lwfinger/rtw88 #205 — *rtw_8821au: Connection breaks after a while*: https://github.com/lwfinger/rtw88/issues/205
- lwfinger/rtw88 #368 — *adapter stops responding* (`-110`): https://github.com/lwfinger/rtw88/issues/368
- Fedora Discussion — *WiFi rtw_8821au dies periodically*: https://discussion.fedoraproject.org/t/wifi-rtw-8821au-dies-periodically/147257
- Arch Linux Forums — *USB device keeps disconnecting and reconnecting*: https://bbs.archlinux.org/viewtopic.php?id=311351
- Arch Linux Forums — *WiFi works then suddenly stops, requiring restart*: https://bbs.archlinux.org/viewtopic.php?id=293949
- LKML — *[BUG] rtw88: hard freeze when power_save enabled (LPS/ASPM conflict)*: https://lkml.iu.edu/hypermail/linux/kernel/2603.1/14597.html
- LKML — *[PATCH] rtw88: disable powersave modes for USB devices*: https://lkml.rescloud.iu.edu/2206.1/03804.html
- morrownr/8821au‑20210708 #133 — *in‑kernel driver; in‑kernel is preferred on 6.14+*: https://github.com/morrownr/8821au-20210708/issues/133
- morrownr/8821au‑20210708 — README (out‑of‑tree driver, now deprecated for 6.14+): https://github.com/morrownr/8821au-20210708/blob/main/README.md
- morrownr/USB‑WiFi — adapter guidance & driver status: https://github.com/morrownr/USB-WiFi
- Arch Wiki — kernel module parameters (`rtw88_core.disable_lps_deep`): https://wiki.archlinux.org/title/Kernel_module

## License

MIT — see [LICENSE](LICENSE).

---

<sub>Keywords: rtw88 wifi disconnects, rtw88_8821au read register failed with -110, RTL8811AU Linux unstable, TP-Link Archer T2U Nano Linux disconnect, USB wifi drops every few hours, wifi dies overnight only reboot fixes, NetworkManager blocked for more than 122 seconds, systemd shutdown hangs a stop job is running, wpa_supplicant SIGKILL shutdown, Realtek USB wifi power save fix, disable_lps_deep, wifi.powersave, Linux Mint Ubuntu Fedora Arch wifi keeps dropping, rtl8821au rtl8812au rtl8814au usb adapter freeze.</sub>
