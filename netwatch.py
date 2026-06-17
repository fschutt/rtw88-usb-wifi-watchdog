#!/usr/bin/env python3
"""
netwatch — monitor a (Realtek rtw88 USB) WiFi link, log its state to disk, and
capture a full diagnostic snapshot the moment the link wedges. Optionally
auto-recover by re-enumerating the USB device (no reboot needed).

Why this exists
---------------
This machine uses a TP-Link Archer T2U Nano (RTL8811AU) on the in-kernel
rtw88_8821au driver. Every few hours the dongle stops answering on the USB bus
(kernel logs "read/write register ... failed with -110" = USB timeout). The
wifi stack then wedges: NetworkManager blocks in uninterruptible-sleep (D) on
the driver mutex, which ALSO makes it un-killable at shutdown -> systemd hangs.

This tool catches that transition with full context so you can confirm the fix
worked, and can optionally power-cycle the dongle to recover without rebooting.

Stdlib only. No pip installs.

Usage
-----
  ./netwatch.py monitor [--interval 20] [--logdir DIR] [--url URL] [--recover]
  ./netwatch.py snapshot [--logdir DIR]      # one-shot full diagnostic dump
  ./netwatch.py status                       # quick human-readable health line

Run `monitor` as your user to just *observe*. Run it as root (or install the
systemd service) with --recover to also auto-recover.
"""
import argparse
import glob
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEF_LOGDIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
DEF_URL = "https://www.gstatic.com/generate_204"   # returns 204, tiny, reliable
DEF_INTERVAL = 20

# Kernel-log patterns that indicate the rtw88 USB dongle is in trouble.
KERN_ERR_PATTERNS = [
    r"failed with -110", r"failed: -110", r"-110\b",
    r"MAC has not been powered", r"firmware failed", r"failed to download firmware",
    r"failed to get tx report", r"rtw_usb", r"hard reset",
    r"Cannot submit", r"reset SIE", r"usb .*device .*not accepting",
    r"blocked for more than", r"rtw_watch_dog", r"rtw_ops_flush",
]
# Subset that specifically means "the device stopped answering on USB" (-> recover)
WEDGE_PATTERNS = [r"-110", r"MAC has not been powered", r"failed to download firmware",
                  r"not accepting address"]


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def now():
    return time.time()


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def run(cmd, timeout=10):
    """Run a command -> (rc, stdout, stderr). Never raises."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except FileNotFoundError:
        return 127, "", "not found: %s" % cmd[0]
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def which(*names):
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    # common sbin fallbacks for non-root PATH
    for n in names:
        for d in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
            cand = os.path.join(d, n)
            if os.path.exists(cand):
                return cand
    return names[0]


def readf(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# device discovery
# --------------------------------------------------------------------------- #
def find_wifi_iface():
    for path in sorted(glob.glob("/sys/class/net/*")):
        if os.path.isdir(os.path.join(path, "wireless")) or \
           os.path.exists(os.path.join(path, "phy80211")):
            return os.path.basename(path)
    return None


def usb_device_dir(iface):
    """Walk up from the netdev to the owning USB device dir (the one with idVendor)."""
    try:
        cur = os.path.realpath("/sys/class/net/%s/device" % iface)
    except Exception:  # noqa: BLE001
        return None
    for _ in range(8):
        if os.path.exists(os.path.join(cur, "idVendor")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


# --------------------------------------------------------------------------- #
# per-sample collectors
# --------------------------------------------------------------------------- #
def wireless_stats(iface):
    out = {}
    try:
        with open("/proc/net/wireless") as f:
            for line in f:
                if line.lstrip().startswith(iface + ":"):
                    parts = line.replace(iface + ":", " ").split()
                    if len(parts) >= 3:
                        out["link"] = parts[1].rstrip(".")
                        out["level_dbm"] = parts[2].rstrip(".")
                        out["noise_dbm"] = parts[3].rstrip(".") if len(parts) > 3 else None
    except Exception:  # noqa: BLE001
        pass
    return out


def iwconfig_info(iface):
    rc, o, _ = run([which("iwconfig"), iface])
    info = {}
    if rc != 0:
        return info
    def grab(pat):
        m = re.search(pat, o)
        return m.group(1) if m else None
    info["essid"] = grab(r'ESSID:"([^"]*)"')
    info["bssid"] = grab(r"Access Point: ?([0-9A-Fa-f:]{17}|Not-Associated)")
    info["bitrate"] = grab(r"Bit Rate[=:]\s*([\d.]+\s*\w+/s)")
    info["power_mgmt"] = grab(r"Power Management:(\w+)")
    info["tx_power"] = grab(r"Tx-Power[=:]\s*(-?\d+\s*dBm)")
    return info


def nm_state(iface):
    rc, o, _ = run([which("nmcli"), "-t", "-f", "DEVICE,STATE,CONNECTION", "device"])
    if rc != 0:
        return {}
    for line in o.splitlines():
        f = line.split(":")
        if f and f[0] == iface:
            return {"state": f[1] if len(f) > 1 else None,
                    "connection": f[2] if len(f) > 2 else None}
    return {}


def usb_power(usbdir):
    if not usbdir:
        return {}
    return {
        "buspath": os.path.basename(usbdir),
        "control": readf(usbdir + "/power/control"),
        "runtime_status": readf(usbdir + "/power/runtime_status"),
        "autosuspend_ms": readf(usbdir + "/power/autosuspend_delay_ms"),
        "idVendor": readf(usbdir + "/idVendor"),
        "idProduct": readf(usbdir + "/idProduct"),
    }


def default_gw():
    rc, o, _ = run([which("ip"), "route", "show", "default"])
    m = re.search(r"default via (\S+) dev (\S+)", o)
    return (m.group(1), m.group(2)) if m else (None, None)


def ping(host, timeout=2):
    if not host:
        return None, None
    rc, o, _ = run([which("ping"), "-c", "1", "-W", str(timeout), host], timeout=timeout + 3)
    if rc == 0:
        m = re.search(r"time=([\d.]+)\s*ms", o)
        return True, (float(m.group(1)) if m else None)
    return False, None


def dns_ok(host="cloudflare.com", timeout=3):
    try:
        socket.setdefaulttimeout(timeout)
        socket.getaddrinfo(host, 443)
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        socket.setdefaulttimeout(None)


def https_ok(url, timeout=5):
    ctx = ssl.create_default_context()
    try:
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "netwatch/1.0"})
        t = now()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return True, r.status, round((now() - t) * 1000)
    except urllib.error.HTTPError as he:      # server answered -> reachable
        return True, he.code, None
    except Exception:  # noqa: BLE001
        return False, None, None


def kernel_errors_since(epoch):
    """Return (matching_lines[-30:], wedge_count) from the kernel journal."""
    rc, o, _ = run([which("journalctl"), "-k", "-S", "@%d" % int(epoch),
                    "--no-pager", "-o", "short-iso"], timeout=20)
    if rc != 0 or not o:
        return [], 0
    lines = [ln for ln in o.splitlines()
             if any(re.search(p, ln) for p in KERN_ERR_PATTERNS)]
    wedge = sum(1 for ln in lines if any(re.search(p, ln) for p in WEDGE_PATTERNS))
    return lines[-30:], wedge


# --------------------------------------------------------------------------- #
# one full sample
# --------------------------------------------------------------------------- #
def sample(iface, usbdir, url, since_epoch):
    gw_ip, gw_dev = default_gw()
    g_ok, g_ms = ping(gw_ip)
    i_ok, i_ms = ping("1.1.1.1")
    d_ok = dns_ok()
    h_ok, h_code, h_ms = https_ok(url)
    kerr, wedge = kernel_errors_since(since_epoch)
    online = bool(i_ok or h_ok)
    return {
        "ts": iso(now()),
        "epoch": int(now()),
        "iface": iface,
        "operstate": readf("/sys/class/net/%s/operstate" % iface),
        "carrier": readf("/sys/class/net/%s/carrier" % iface),
        "wireless": wireless_stats(iface),
        "iw": iwconfig_info(iface),
        "nm": nm_state(iface),
        "usb": usb_power(usbdir),
        "net": {
            "gw_ip": gw_ip, "gw_dev": gw_dev,
            "ping_gw": g_ok, "ping_gw_ms": g_ms,
            "ping_8888": i_ok, "ping_1111_ms": i_ms,
            "dns": d_ok,
            "https": h_ok, "https_code": h_code, "https_ms": h_ms,
            "online": online,
        },
        "kernel_errors_new": len(kerr),
        "kernel_wedge_signals": wedge,
        "_kerr_lines": kerr,
    }


def health_line(s):
    n = s["net"]
    iw = s["iw"]
    return ("%s  oper=%s carrier=%s  link=%s lvl=%sdBm  pm=%s  rate=%s  "
            "NM=%s  online=%s (gw=%s 1.1.1.1=%s dns=%s https=%s)  kerr=%d wedge=%d") % (
        s["iface"], s["operstate"], s["carrier"],
        s["wireless"].get("link"), s["wireless"].get("level_dbm"),
        iw.get("power_mgmt"), iw.get("bitrate"),
        s["nm"].get("state"), n["online"],
        n["ping_gw"], n["ping_8888"], n["dns"], n["https_code"] or n["https"],
        s["kernel_errors_new"], s["kernel_wedge_signals"])


# --------------------------------------------------------------------------- #
# full diagnostic dump (incident snapshot / `snapshot` subcommand)
# --------------------------------------------------------------------------- #
def full_dump(iface, usbdir):
    cmds = [
        ("date", ["date"]),
        ("uptime", ["uptime"]),
        ("uname", ["uname", "-a"]),
        ("ip addr", [which("ip"), "addr"]),
        ("ip route", [which("ip"), "route"]),
        ("iwconfig", [which("iwconfig"), iface]),
        ("nmcli device show", [which("nmcli"), "device", "show", iface]),
        ("nmcli general", [which("nmcli"), "general", "status"]),
        ("lsusb", [which("lsusb")]),
        ("lsusb -t", [which("lsusb"), "-t"]),
        ("rfkill", [which("rfkill"), "list"]),
        ("kernel log (last 250)", [which("journalctl"), "-k", "-n", "250", "--no-pager", "-o", "short-iso"]),
        ("NetworkManager log (last 120)", [which("journalctl"), "-u", "NetworkManager",
                                           "-n", "120", "--no-pager", "-o", "short-iso"]),
    ]
    parts = []
    parts.append("/proc/net/wireless:\n" + (readf("/proc/net/wireless") or "n/a"))
    if usbdir:
        parts.append("USB power (%s):\n  control=%s runtime_status=%s autosuspend_ms=%s" % (
            os.path.basename(usbdir),
            readf(usbdir + "/power/control"),
            readf(usbdir + "/power/runtime_status"),
            readf(usbdir + "/power/autosuspend_delay_ms")))
    for title, cmd in cmds:
        rc, o, e = run(cmd, timeout=25)
        parts.append("===== %s =====\n%s%s" % (title, o, ("\n[stderr] " + e) if e.strip() else ""))
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# recovery (root only)
# --------------------------------------------------------------------------- #
def recover_usb(usbdir, logfn):
    """Re-enumerate the USB device, like a physical replug. Requires root."""
    if os.geteuid() != 0:
        logfn("recover: SKIPPED — needs root. Run the systemd service (root) or sudo.")
        return False
    if not usbdir:
        logfn("recover: SKIPPED — USB device path unknown.")
        return False
    busid = os.path.basename(usbdir)
    try:
        logfn("recover: unbinding USB %s" % busid)
        with open("/sys/bus/usb/drivers/usb/unbind", "w") as f:
            f.write(busid)
        time.sleep(3)
        logfn("recover: re-binding USB %s" % busid)
        with open("/sys/bus/usb/drivers/usb/bind", "w") as f:
            f.write(busid)
        time.sleep(6)
        logfn("recover: USB rebind complete")
        return True
    except Exception as ex:  # noqa: BLE001
        logfn("recover: unbind/bind failed (%s); trying module reload" % ex)
        run(["modprobe", "-r", "rtw88_8821au"], timeout=20)
        time.sleep(2)
        run(["modprobe", "rtw88_8821au"], timeout=20)
        time.sleep(6)
        logfn("recover: module reload attempted")
        return True


# --------------------------------------------------------------------------- #
# subcommands
# --------------------------------------------------------------------------- #
def cmd_monitor(args):
    logdir = os.path.abspath(os.path.expanduser(args.logdir))
    os.makedirs(logdir, exist_ok=True)
    samples_path = os.path.join(logdir, "samples.jsonl")
    events_path = os.path.join(logdir, "events.log")

    def event(msg):
        line = "%s  %s" % (iso(now()), msg)
        print(line, flush=True)
        try:
            with open(events_path, "a") as f:
                f.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass

    iface = args.iface or find_wifi_iface()
    if not iface:
        event("FATAL: no wireless interface found")
        return 2
    usbdir = usb_device_dir(iface)
    event("netwatch monitor START iface=%s usb=%s interval=%ss recover=%s url=%s logdir=%s" % (
        iface, os.path.basename(usbdir) if usbdir else "?", args.interval,
        args.recover, args.url, logdir))
    if args.recover and os.geteuid() != 0:
        event("NOTE: --recover set but not running as root; will detect but not recover.")

    since = now()                 # only count kernel errors from now on
    incident = False
    healthy_streak = 0
    fail_streak = 0
    last_recover = 0.0

    while True:
        try:
            s = sample(iface, usbdir, args.url, since)
        except Exception as ex:  # noqa: BLE001
            event("sample error: %r" % ex)
            time.sleep(args.interval)
            continue
        since = s["epoch"]        # advance kernel-log window

        # persist the sample (drop the bulky raw lines from the JSONL row)
        row = dict(s)
        kerr_lines = row.pop("_kerr_lines", [])
        try:
            with open(samples_path, "a") as f:
                f.write(json.dumps(row) + "\n")
        except Exception:  # noqa: BLE001
            pass

        # trouble heuristics
        online = s["net"]["online"]
        wedge = s["kernel_wedge_signals"] > 0
        operdown = s["operstate"] not in ("up", "unknown", None)
        if online and not wedge:
            fail_streak = 0
        else:
            fail_streak += 1
        trouble = wedge or operdown or (fail_streak >= 2 and not online)

        if trouble and not incident:
            incident = True
            healthy_streak = 0
            ipath = os.path.join(logdir, "incident-%s.txt" % datetime.fromtimestamp(
                now()).strftime("%Y%m%d-%H%M%S"))
            reason = "kernel wedge signals" if wedge else (
                "interface down" if operdown else "no connectivity")
            event("INCIDENT START (%s) — %s" % (reason, health_line(s)))
            try:
                with open(ipath, "w") as f:
                    f.write("INCIDENT %s\nreason: %s\n\n" % (s["ts"], reason))
                    if kerr_lines:
                        f.write("recent kernel error lines:\n  " +
                                "\n  ".join(kerr_lines) + "\n\n")
                    f.write(full_dump(iface, usbdir))
                event("incident snapshot -> %s" % ipath)
            except Exception as ex:  # noqa: BLE001
                event("incident snapshot failed: %r" % ex)
            if args.recover and (now() - last_recover) > args.recover_cooldown:
                last_recover = now()
                recover_usb(usbdir, event)
        elif trouble and incident:
            # ongoing; re-attempt recovery if wedge persists and cooldown elapsed
            if args.recover and wedge and (now() - last_recover) > args.recover_cooldown:
                last_recover = now()
                event("INCIDENT ongoing, wedge persists — retrying recovery")
                recover_usb(usbdir, event)
        elif not trouble and incident:
            healthy_streak += 1
            if healthy_streak >= 3:
                incident = False
                fail_streak = 0
                event("INCIDENT END — link healthy again. %s" % health_line(s))
        else:
            if args.verbose:
                event(health_line(s))

        time.sleep(args.interval)


def cmd_snapshot(args):
    iface = args.iface or find_wifi_iface()
    if not iface:
        print("no wireless interface found", file=sys.stderr)
        return 2
    usbdir = usb_device_dir(iface)
    logdir = os.path.abspath(os.path.expanduser(args.logdir))
    os.makedirs(logdir, exist_ok=True)
    path = os.path.join(logdir, "snapshot-%s.txt" % datetime.fromtimestamp(
        now()).strftime("%Y%m%d-%H%M%S"))
    text = "SNAPSHOT %s  iface=%s usb=%s\n\n" % (
        iso(now()), iface, os.path.basename(usbdir) if usbdir else "?")
    text += full_dump(iface, usbdir)
    with open(path, "w") as f:
        f.write(text)
    print("wrote %s" % path)
    return 0


def cmd_status(args):
    iface = args.iface or find_wifi_iface()
    if not iface:
        print("no wireless interface found", file=sys.stderr)
        return 2
    usbdir = usb_device_dir(iface)
    s = sample(iface, usbdir, args.url, now() - 120)
    print(iso(now()) + "  " + health_line(s))
    if s["_kerr_lines"]:
        print("recent kernel errors:")
        for ln in s["_kerr_lines"][-8:]:
            print("  " + ln)
    return 0


def main():
    p = argparse.ArgumentParser(description="Monitor/diagnose a flaky (rtw88 USB) WiFi link.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--iface", help="wireless iface (auto-detected if omitted)")
        sp.add_argument("--logdir", default=DEF_LOGDIR)
        sp.add_argument("--url", default=DEF_URL, help="HTTPS reachability probe URL")

    m = sub.add_parser("monitor", help="continuous monitoring loop")
    common(m)
    m.add_argument("--interval", type=int, default=DEF_INTERVAL)
    m.add_argument("--recover", action="store_true",
                   help="auto re-enumerate the USB dongle on wedge (needs root)")
    m.add_argument("--recover-cooldown", type=int, default=120)
    m.add_argument("--verbose", action="store_true", help="log every healthy sample too")
    m.set_defaults(func=cmd_monitor)

    sn = sub.add_parser("snapshot", help="one-shot full diagnostic dump")
    common(sn)
    sn.set_defaults(func=cmd_snapshot)

    st = sub.add_parser("status", help="quick health line")
    common(st)
    st.set_defaults(func=cmd_status)

    args = p.parse_args()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
