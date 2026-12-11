#!/usr/bin/env python3
"""Read-only snapshot and deterministic parser for Android devices via ADB.

Writes:
  ~/.mac-optimizer/android/runs/<stamp>.txt
  ~/.mac-optimizer/android/latest/summary.json
  ~/.mac-optimizer/android/latest/bloat-items.json
  ~/.mac-optimizer/android/latest/doze-items.json

Prints the snapshot path to stdout. Never modifies anything on the phone.
"""
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import android_actions as aa  # noqa: E402

BASE = Path(os.environ.get("MAC_OPTIMIZER_HOME", Path.home() / ".mac-optimizer")) / "android"
RUNS = BASE / "runs"
LATEST = BASE / "latest"

# Known preinstalled bloat / telemetry / background-heavy OEM packages (label, description, default_checked)
KNOWN_BLOAT = {
    "com.facebook.appmanager": ("Meta App Manager", "Instalador/actualizador silencioso de Meta en segundo plano", True),
    "com.facebook.system": ("Meta App Installer", "Servicio preinstalado de Meta en segundo plano", True),
    "com.facebook.services": ("Meta Services", "Servicio de telemetría/actualizaciones de Meta", True),
    "com.sec.android.diagmonagent": ("Samsung DiagMonAgent", "Envío de diagnósticos y telemetría de Samsung", True),
    "com.samsung.android.rubin.app": ("Samsung Customization Service", "Perfilado de uso y escaneo BT no optimizado en background", True),
    "com.samsung.android.smartsuggestions": ("Samsung Smart Suggestions", "Sugerencias inteligentes (~140 MB RAM + wakeups)", False),
    "com.samsung.android.bixby.wakeup": ("Bixby Voice Wakeup", "Escucha/activación por voz de Bixby", False),
    "com.samsung.android.bixby.agent": ("Bixby Voice", "Asistente Bixby de Samsung", False),
    "com.samsung.android.bixbyvision.framework": ("Bixby Vision", "Framework de cámara/visión de Bixby", False),
    "com.microsoft.appmanager": ("Link to Windows / Your Phone", "Sincronización continua con Windows en segundo plano", False),
    "com.microsoft.skydrive": ("OneDrive (preinstalado)", "Respaldo continuo de cámara/archivos en segundo plano", False),
    "com.samsung.android.game.gos": ("Samsung Game Optimizing Service", "Optimización/limitación de juegos de Samsung", False),
    "com.samsung.android.app.tips": ("Samsung Tips", "Consejos y sugerencias de One UI", True),
    "com.samsung.android.ardrawing": ("AR Doodle", "App de dibujo en realidad aumentada", False),
    "com.samsung.android.aremoji": ("AR Emoji", "App de emojis AR", False),
    "com.samsung.android.arzone": ("AR Zone", "Hub de apps AR preinstaladas", False),
}

TRUSTED_INSTALLERS = {
    "com.android.vending",
    "com.sec.android.app.samsungapps",
    "com.google.android.packageinstaller",
    "com.samsung.android.packageinstaller",
}


def dur_to_sec(text):
    if not text:
        return 0.0
    total = 0.0
    for val, unit in re.findall(r"(\d+)\s*(d|h|m|s|ms)\b", text):
        v = int(val)
        if unit == "d":
            total += v * 86400
        elif unit == "h":
            total += v * 3600
        elif unit == "m":
            total += v * 60
        elif unit == "s":
            total += v
        elif unit == "ms":
            total += v / 1000.0
    return round(total, 1)


def fmt_dur(sec):
    s = int(round(sec or 0))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def adb_cmd(adb, serial, args, timeout=25):
    try:
        r = subprocess.run([adb, "-s", serial, "shell", *args], capture_output=True, text=True, timeout=timeout)
        return r.stdout
    except Exception:
        return ""


def parse_props(raw, serial, transport):
    d = {"serial": serial, "transport": transport}
    for line in raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip().lower()] = v.strip()
    oneui = d.get("oneui", "")
    if oneui.isdigit() and len(oneui) >= 5:
        major = int(oneui[:-4])
        minor = int(oneui[-4:-2])
        d["oneui_display"] = f"{major}.{minor}" if minor else str(major)
    else:
        d["oneui_display"] = oneui or None
    return d


def parse_battery(raw):
    def num(pat, div=1.0, as_int=False):
        m = re.search(pat, raw, re.M)
        if not m:
            return None
        v = float(m.group(1)) / div
        return int(round(v)) if as_int else round(v, 1)

    level = num(r"^\s*level:\s*(\d+)", as_int=True)
    temp_c = num(r"^\s*temperature:\s*(-?\d+)", div=10.0)
    voltage_mv = num(r"^\s*voltage:\s*(\d+)", as_int=True)
    current_ma = num(r"^\s*current now:\s*(-?\d+)", as_int=True)
    cc_uah = num(r"^\s*[Cc]harge counter:\s*(\d+)", as_int=True)
    bsoh = num(r"mSavedBatteryBsoh:\s*\[?(\d+)\]?", as_int=True)
    asoc = num(r"mSavedBatteryAsoc:\s*\[?(\d+)\]?", as_int=True)
    usage_raw = num(r"mSavedBatteryUsage:\s*\[?(\d+)\]?", as_int=True)
    std_cycles = num(r"\bcycle_count:\s*(\d+)", as_int=True)
    cycles = round(usage_raw / 100.0) if usage_raw else (std_cycles if std_cycles else None)
    max_temp_c = num(r"mSavedBatteryMaxTemp:\s*(\d+)", div=10.0)
    protect_mode = num(r"mProtectBatteryMode:\s*(\d+)", as_int=True)
    first_use = (re.search(r"battery FirstUseDate:\s*\[(\d+)\]", raw) or [None, None])[1]

    ac = "AC powered: true" in raw
    usb = "USB powered: true" in raw
    wl = "Wireless powered: true" in raw
    source = "AC" if ac else "Wireless" if wl else "USB" if usb else "Battery"
    status_code = num(r"^\s*status:\s*(\d+)", as_int=True)
    status_map = {1: "unknown", 2: "charging", 3: "discharging", 4: "not_charging", 5: "full"}

    return {
        "level": level,
        "status": status_map.get(status_code, "unknown"),
        "source": source,
        "temp_c": temp_c,
        "voltage_mv": voltage_mv,
        "current_ma": current_ma,
        "charge_counter_mah": round(cc_uah / 1000.0) if cc_uah else None,
        "health_bsoh": bsoh,
        "health_asoc": asoc,
        "cycles": cycles,
        "first_use_date": first_use,
        "protect_mode": protect_mode,
        "max_temp_c": max_temp_c,
    }


def parse_uid_map(raw):
    m_map = {
        "0": "root/kernel",
        "1000": "android.system (UID 1000)",
        "1001": "com.android.phone",
        "1002": "com.android.bluetooth",
        "1010": "wifi",
        "1013": "mediaserver",
        "1041": "audioserver",
        "1046": "media.swcodec",
        "1047": "cameraserver",
        "1073": "com.android.networkstack",
        "-5": "mobile_radio (sistema)",
    }
    for line in raw.splitlines():
        m = re.match(r"package:(\S+)\s+uid:(\d+)", line)
        if m:
            pkg, uid = m.group(1), int(m.group(2))
            if uid >= 10000:
                key = f"u0a{uid - 10000}"
                m_map[key] = f"{m_map[key]}, {pkg}" if key in m_map else pkg
            elif str(uid) not in m_map:
                m_map[str(uid)] = pkg
    return m_map


def parse_batterystats(raw, uid_map):
    # Fallback UID resolution for recently uninstalled/disabled apps still present in batterystats
    uid_map = dict(uid_map)
    cur_uid = None
    for line in raw.splitlines():
        um = re.match(r"^  (u\da\d+):$", line)
        if um:
            cur_uid = um.group(1)
        elif cur_uid and cur_uid not in uid_map:
            pm_line = re.match(r"^\s+Proc ([\w.]+):", line)
            if pm_line:
                uid_map[cur_uid] = f"{pm_line.group(1)} (eliminada)"

    def uid_name(u):
        if u in uid_map:
            return uid_map[u]
        return f"{u} (eliminada)" if re.match(r"^u\da\d+$", u) else u

    def find_dur(pat):
        m = re.search(pat, raw)
        return dur_to_sec(m.group(1)) if m else 0.0

    def find_num(pat, as_int=False):
        m = re.search(pat, raw)
        if not m:
            return None
        v = float(m.group(1).replace(",", "."))
        return int(round(v)) if as_int else round(v, 1)

    time_on_batt = find_dur(r"  Time on battery:\s+([^\(]+)\(")
    screen_on = find_dur(r"  Screen on:\s+([^\(]+)\(")
    screen_off_m = re.search(r"  Time on battery screen off:\s+([^\(]+)\([^)]+\)\s+realtime,\s+([^\(]+)\(", raw)
    screen_off = dur_to_sec(screen_off_m.group(1)) if screen_off_m else max(0.0, time_on_batt - screen_on)
    screen_off_uptime = dur_to_sec(screen_off_m.group(2)) if screen_off_m else 0.0
    deep_doze = find_dur(r"  Device full idling:\s+([^\(]+)\(")
    light_doze = find_dur(r"  Device light idling:\s+([^\(]+)\(")
    deep_doze_pct = round(deep_doze / screen_off * 100, 1) if screen_off > 60 else None

    dis_lo = find_num(r"Amount discharged \(lower bound\):\s+(\d+)", as_int=True)
    dis_on = find_num(r"Amount discharged while screen on:\s+(\d+)", as_int=True)
    dis_off = find_num(r"Amount discharged while screen off:\s+(\d+)", as_int=True)
    off_rate = round(dis_off / (screen_off / 3600.0), 2) if (dis_off is not None and screen_off >= 1800) else None

    # Global estimated power use
    global_power = {}
    gm = re.search(r"  Estimated power use \(mAh\):(.*?)(?=\n  UID |\n  All kernel|\n  All partial)", raw, re.S)
    if gm:
        gtxt = gm.group(1)
        sections = re.split(r"\n      \(([^)]+)\)\n", gtxt)
        # sections[0] is Global
        for k in ("screen", "cpu", "mobile_radio", "wifi", "bluetooth", "wakelock", "gnss", "sensors", "ambient_display", "video", "audio"):
            km = re.search(rf"^\s+{k}:\s+([\d.]+)", sections[0], re.M)
            if km:
                global_power[k] = round(float(km.group(1)), 1)
        for i in range(1, len(sections) - 1, 2):
            sec_name, sec_body = sections[i], sections[i + 1]
            if sec_name.startswith("on battery, screen off"):
                for k in ("cpu", "mobile_radio", "wifi", "bluetooth", "wakelock", "gnss"):
                    km = re.search(rf"^\s+{k}:\s+([\d.]+)", sec_body, re.M)
                    if km:
                        global_power[f"{k}_screen_off"] = round(float(km.group(1)), 1)

    # Per-UID estimated power use
    top_apps = []
    pm = re.search(r"  Estimated power use \(mAh\):.*?(?=\n  All kernel wake locks:|\n  All partial wake locks:)", raw, re.S)
    if pm:
        for blk in re.split(r"\n  UID ", pm.group(0))[1:]:
            lines = blk.splitlines()
            hm = re.match(r"(\S+):\s+([\d.]+)", lines[0])
            if not hm:
                continue
            uid, total_mah = hm.group(1), round(float(hm.group(2)), 1)
            off = {"cpu": 0.0, "mobile_radio": 0.0, "wakelock": 0.0, "wifi": 0.0, "bluetooth": 0.0, "gnss": 0.0}
            for l in lines[1:]:
                if "(on battery, screen off/doze)" in l:
                    for k in off:
                        km = re.search(rf"\b{k}=([\d.]+)", l)
                        if km:
                            off[k] = round(float(km.group(1)), 1)
            off_total = round(sum(off.values()), 1)
            top_apps.append({
                "uid": uid,
                "name": uid_name(uid),
                "mah": total_mah,
                "screen_off_mah": off_total,
                **{f"off_{k}": v for k, v in off.items() if v > 0},
            })
    top_apps.sort(key=lambda r: -r["mah"])

    # Partial wakelocks
    partial_wls = []
    wm = re.search(r"  All partial wake locks:\n(.*?)(?=\n  All |\n\n)", raw, re.S)
    if wm:
        for l in wm.group(1).splitlines()[:15]:
            lm = re.match(r"\s*Wake lock (\S+) (.+?):\s+(.+?)\s+\((\d+) times\)", l)
            if lm:
                uid, tag, dur_s, count = lm.group(1), lm.group(2).strip(), lm.group(3).strip(), int(lm.group(4))
                partial_wls.append({
                    "uid": uid,
                    "app": uid_name(uid),
                    "tag": tag[:90],
                    "sec": dur_to_sec(dur_s),
                    "dur": fmt_dur(dur_to_sec(dur_s)),
                    "count": count,
                })

    # Kernel wakelocks
    kernel_wls = []
    kwm = re.search(r"  All kernel wake locks:\n(.*?)(?=\n  All |\n\n)", raw, re.S)
    if kwm:
        for l in kwm.group(1).splitlines()[:10]:
            lm = re.match(r"\s*Kernel Wake lock (.+?):\s+(.+?)\s+\((\d+) times\)", l)
            if lm:
                sec = dur_to_sec(lm.group(2))
                kernel_wls.append({"name": lm.group(1).strip(), "sec": sec, "dur": fmt_dur(sec), "count": int(lm.group(3))})

    # Wakeup reasons
    wakeups = []
    wrm = re.search(r"  All wakeup reasons:\n(.*?)(?=\n  All |\n\n)", raw, re.S)
    if wrm:
        for l in wrm.group(1).splitlines()[:10]:
            lm = re.match(r"\s*Wakeup reason (.+?):\s+(.+?)\s+\((\d+) times\)", l)
            if lm:
                sec = dur_to_sec(lm.group(2))
                wakeups.append({"reason": lm.group(1).strip()[:80], "sec": sec, "dur": fmt_dur(sec), "count": int(lm.group(3))})

    # Background Bluetooth scanners
    bt_scanners = []
    cur_uid = None
    for line in raw.splitlines():
        um = re.match(r"^  (u\da\d+|\d+):$", line)
        if um:
            cur_uid = um.group(1)
        elif cur_uid and "Bluetooth Scan (background realtime):" in line:
            dm = re.search(r":\s+([^\(]+)\(", line)
            sec = dur_to_sec(dm.group(1)) if dm else 0.0
            if sec >= 60:
                bt_scanners.append({"uid": cur_uid, "app": uid_map.get(cur_uid, cur_uid), "sec": sec, "dur": fmt_dur(sec)})
    bt_scanners.sort(key=lambda x: -x["sec"])

    return {
        "capacity_mah": find_num(r"Estimated battery capacity:\s+([\d.]+)", as_int=True),
        "start_clock": (re.search(r"Start clock time:\s+(\S+)", raw) or [None, None])[1],
        "time_on_battery_s": time_on_batt,
        "screen_on_s": screen_on,
        "screen_off_s": screen_off,
        "screen_off_uptime_s": screen_off_uptime,
        "deep_doze_s": deep_doze,
        "light_doze_s": light_doze,
        "deep_doze_pct": deep_doze_pct,
        "discharge_pct": dis_lo,
        "discharge_screen_on_pct": dis_on,
        "discharge_screen_off_pct": dis_off,
        "screen_off_rate_pct_h": off_rate,
        "drain_mah": find_num(r"  Discharge:\s+([\d.]+)\s+mAh"),
        "screen_on_mah": find_num(r"  Screen on discharge:\s+([\d.]+)\s+mAh"),
        "screen_off_mah": find_num(r"  Screen off discharge:\s+([\d.]+)\s+mAh"),
        "connectivity_changes": find_num(r"  Connectivity changes:\s+(\d+)", as_int=True),
        "weak_signal_s": find_dur(r"Weak signal time:\s+(.+)"),
        "mobile_active_s": find_dur(r"Mobile active time:\s+(.+)"),
        "mobile_active_5g_s": find_dur(r"Mobile active 5G time:\s+(.+)"),
        "bt_scan_s": find_dur(r"  Bluetooth scan time:\s+(.+)"),
        "wifi_multicast_s": find_dur(r"  Total WiFi Multicast wakelock time:\s+(.+)"),
        "partial_wakelock_s": find_dur(r"  Total partial wakelock time:\s+(.+)"),
        "global_power_mah": global_power,
        "top_apps": top_apps[:20],
        "top_partial_wakelocks": partial_wls,
        "top_kernel_wakelocks": kernel_wls,
        "top_wakeup_reasons": wakeups,
        "top_bt_scanners": bt_scanners[:10],
    }


def parse_meminfo(raw):
    def kb(pat):
        m = re.search(pat, raw)
        return int(m.group(1).replace(",", "")) / (1024 * 1024) if m else None

    zram_m = re.search(r"ZRAM:\s+([\d,]+)K physical used for\s+([\d,]+)K in swap\s+\(([\d,]+)K total swap\)", raw)
    procs = []
    pm = re.search(r"Total PSS by process:\n(.*?)\n\n", raw, re.S)
    if pm:
        for l in pm.group(1).splitlines()[:15]:
            lm = re.match(r"\s*([\d,]+)K:\s+(\S+)", l)
            if lm:
                procs.append({"name": lm.group(2), "mb": round(int(lm.group(1).replace(",", "")) / 1024, 1)})
    return {
        "total_gb": round(kb(r"Total RAM:\s+([\d,]+)K") or 0, 2),
        "free_gb": round(kb(r"Free RAM:\s+([\d,]+)K") or 0, 2),
        "used_gb": round(kb(r"Used RAM:\s+([\d,]+)K") or 0, 2),
        "lost_gb": round(kb(r"Lost RAM:\s+([\d,]+)K") or 0, 2),
        "zram_phys_gb": round(int(zram_m.group(1).replace(",", "")) / (1024 * 1024), 2) if zram_m else None,
        "zram_swap_gb": round(int(zram_m.group(2).replace(",", "")) / (1024 * 1024), 2) if zram_m else None,
        "zram_total_gb": round(int(zram_m.group(3).replace(",", "")) / (1024 * 1024), 2) if zram_m else None,
        "top_processes": procs,
    }


def parse_cpu_thermal(cpu_raw, therm_raw):
    lm = re.search(r"Load:\s+([\d.]+)\s*/\s*([\d.]+)\s*/\s*([\d.]+)", cpu_raw)
    procs = []
    for l in cpu_raw.splitlines():
        pm = re.match(r"\s*([\d.]+)%\s+\d+/([^:]+):", l)
        if pm:
            procs.append({"name": pm.group(2).strip(), "cpu_pct": float(pm.group(1))})
        if len(procs) >= 12:
            break
    ts = re.search(r"Thermal Status:\s+(\d+)", therm_raw)
    temps = {}
    # Prefer HAL current temperatures if present
    src = therm_raw.split("Current temperatures from HAL:")[-1] if "Current temperatures from HAL:" in therm_raw else therm_raw
    for tm in re.finditer(r"Temperature\{mValue=([\d.-]+),[^}]*mName=([^,}]+)", src):
        v = float(tm.group(1))
        if v > 0:
            temps[tm.group(2).strip()] = round(v, 1)
    return {
        "load1": float(lm.group(1)) if lm else None,
        "load5": float(lm.group(2)) if lm else None,
        "load15": float(lm.group(3)) if lm else None,
        "thermal_status": int(ts.group(1)) if ts else None,
        "temps": temps,
        "top_processes": procs,
    }


def parse_storage(df_raw, ds_raw):
    total_gb = used_gb = free_gb = use_pct = None
    for l in df_raw.splitlines()[1:]:
        parts = l.split()
        if len(parts) >= 6 and parts[5] == "/data" and parts[1].isdigit():
            total_gb = round(int(parts[1]) / (1024 * 1024), 1)
            used_gb = round(int(parts[2]) / (1024 * 1024), 1)
            free_gb = round(int(parts[3]) / (1024 * 1024), 1)
            use_pct = int(parts[4].rstrip("%")) if parts[4].endswith("%") else None
            break

    def gb_bytes(pat):
        m = re.search(pat, ds_raw)
        return round(int(m.group(1)) / (1024 ** 3), 2) if m else 0.0

    top_cache, top_total = [], []
    try:
        pkgs = json.loads(re.search(r"Package Names:\s*(\[.*?\])", ds_raw).group(1))
        apps = json.loads(re.search(r"App Sizes:\s*(\[.*?\])", ds_raw).group(1))
        data = json.loads(re.search(r"App Data Sizes:\s*(\[.*?\])", ds_raw).group(1))
        caches = json.loads(re.search(r"Cache Sizes:\s*(\[.*?\])", ds_raw).group(1))
        rows = [
            {
                "pkg": p,
                "cache_mb": round(c / 1e6, 1),
                "data_mb": round(d / 1e6, 1),
                "app_mb": round(a / 1e6, 1),
                "total_mb": round((a + d + c) / 1e6, 1),
            }
            for p, a, d, c in zip(pkgs, apps, data, caches)
        ]
        top_cache = sorted([r for r in rows if r["cache_mb"] >= 50], key=lambda r: -r["cache_mb"])[:12]
        top_total = sorted(rows, key=lambda r: -r["total_mb"])[:12]
    except Exception:
        pass

    return {
        "total_gb": total_gb,
        "used_gb": used_gb,
        "free_gb": free_gb,
        "use_pct": use_pct,
        "app_gb": gb_bytes(r"App Size:\s*(\d+)"),
        "app_data_gb": gb_bytes(r"App Data Size:\s*(\d+)"),
        "app_cache_gb": gb_bytes(r"App Cache Size:\s*(\d+)"),
        "photos_gb": gb_bytes(r"Photos Size:\s*(\d+)"),
        "videos_gb": gb_bytes(r"Videos Size:\s*(\d+)"),
        "audio_gb": gb_bytes(r"Audio Size:\s*(\d+)"),
        "system_gb": gb_bytes(r"System Size:\s*(\d+)"),
        "other_gb": gb_bytes(r"Other Size:\s*(\d+)"),
        "top_cache_apps": top_cache,
        "top_total_apps": top_total,
    }


def parse_alarms(raw):
    m = re.search(r"Alarm Stats:\n(.*)", raw, re.S)
    if not m:
        return []
    stats = []
    for lm in re.finditer(r"^\s+([^:\s]+):(\S+)\s+\+(\S+)\s+running,\s+(\d+)\s+wakeups:", m.group(1), re.M):
        w = int(lm.group(4))
        if w > 0:
            stats.append({"pkg": lm.group(2), "wakeups": w, "running": lm.group(3)})
    stats.sort(key=lambda x: -x["wakeups"])
    return stats[:15]


def parse_doze(raw):
    m = re.search(r"Whitelist user apps:\n(.*?)(?=\n  Whitelist|\n\n)", raw, re.S)
    user_wl = [l.strip() for l in m.group(1).splitlines() if l.strip()] if m else []
    m2 = re.search(r"Whitelist \(except idle\) system apps:\n(.*?)(?=\n  Whitelist|\n\n)", raw, re.S)
    sys_count = len([l for l in m2.group(1).splitlines() if l.strip()]) if m2 else 0
    return user_wl, sys_count


def parse_settings(glob_raw, sys_raw, sec_raw):
    wanted = {
        "global": ("wifi_scan_always_enabled", "ble_scan_always_enabled", "protect_battery", "low_power",
                   "adaptive_battery_management_enabled", "preferred_network_mode", "ram_expand_size"),
        "system": ("aod_mode", "aod_tap_to_show_mode", "nearby_scanning_enabled", "mcf_continuity"),
        "secure": ("refresh_rate_mode", "location_mode"),
    }
    out = {}
    for ns, raw in (("global", glob_raw), ("system", sys_raw), ("secure", sec_raw)):
        kv = {}
        for line in raw.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k] = v
        for k in wanted[ns]:
            if k in kv:
                out[k] = kv[k]
    return out


def parse_apps(third_raw, sys_raw, disabled_raw, doze_user):
    third = []
    sideloaded = []
    for line in third_raw.splitlines():
        m = re.match(r"package:(\S+)\s+installer=(\S+)", line)
        if m:
            pkg, inst = m.group(1), m.group(2)
            third.append(pkg)
            if inst not in TRUSTED_INSTALLERS and inst != "null":
                sideloaded.append({"pkg": pkg, "installer": inst})
            elif inst == "null":
                sideloaded.append({"pkg": pkg, "installer": "sideload/manual"})
    sys_pkgs = [l.replace("package:", "").strip() for l in sys_raw.splitlines() if l.startswith("package:")]
    disabled = {l.replace("package:", "").strip() for l in disabled_raw.splitlines() if l.startswith("package:")}
    installed_all = set(third) | set(sys_pkgs)

    bloat = []
    for pkg, (label, desc, default_checked) in KNOWN_BLOAT.items():
        if pkg in installed_all and pkg not in disabled:
            ok, why = aa.check_package(pkg)
            bloat.append({
                "key": pkg,
                "label": f"{label} ({pkg})",
                "detail": desc,
                "checked": default_checked and ok,
                "locked": None if ok else why,
            })

    doze_items = []
    for pkg in doze_user:
        ok, why = aa.check_package(pkg)
        doze_items.append({
            "key": pkg,
            "label": pkg,
            "detail": "Exenta de Deep Doze (puede consumir batería con pantalla apagada)",
            "checked": False,
            "locked": None if ok else why,
        })

    return {
        "third_party_count": len(third),
        "system_count": len(sys_pkgs),
        "disabled_count": len(disabled),
        "doze_whitelist_user": doze_user,
        "notable_bloat": bloat,
        "sideloaded": sideloaded[:20],
    }, bloat, doze_items


def render_text_snapshot(summary):
    d = summary["device"]
    b = summary["battery"]
    bs = summary["batterystats"]
    m = summary["memory"]
    c = summary["cpu"]
    st = summary["storage"]
    ap = summary["apps"]
    se = summary["settings"]

    lines = [
        "===== DEVICE =====",
        f"Model: {d.get('manufacturer', '')} {d.get('model', '')} (serial: {d.get('serial')}, transport: {d.get('transport')})",
        f"Android: {d.get('android')} (SDK {d.get('sdk')})  One UI: {d.get('oneui_display') or '—'}  Security patch: {d.get('security_patch')}",
        f"SoC: {d.get('soc')}  Uptime: {d.get('uptime')}",
        "",
        "===== BATTERY (HARDWARE & HEALTH) =====",
        f"Level: {b['level']}% ({b['status']}, source: {b['source']})  Temp: {b['temp_c']}°C  Voltage: {b['voltage_mv']} mV  Current: {b['current_ma']} mA",
        f"Health BSOH: {b['health_bsoh']}%  ASOC: {b['health_asoc']}%  Cycles: {b['cycles']}  First use: {b['first_use_date']}  Max temp ever: {b['max_temp_c']}°C",
        f"Protect Battery mode: {b['protect_mode']}  Charge counter: {b['charge_counter_mah']} mAh / capacity {bs['capacity_mah']} mAh",
        "",
        "===== BATTERYSTATS (SINCE LAST FULL CHARGE) =====",
        f"Start: {bs['start_clock']}  On battery: {fmt_dur(bs['time_on_battery_s'])}  Screen on: {fmt_dur(bs['screen_on_s'])}  Screen off: {fmt_dur(bs['screen_off_s'])}",
        f"Screen-off awake (uptime): {fmt_dur(bs['screen_off_uptime_s'])}  Deep Doze: {fmt_dur(bs['deep_doze_s'])} ({bs['deep_doze_pct']}%)  Light Doze: {fmt_dur(bs['light_doze_s'])}",
        f"Discharged: {bs['discharge_pct']}% ({bs['drain_mah']} mAh) — Screen on: {bs['discharge_screen_on_pct']}% ({bs['screen_on_mah']} mAh), Screen off: {bs['discharge_screen_off_pct']}% ({bs['screen_off_mah']} mAh, ~{bs['screen_off_rate_pct_h']}%/h)",
        f"Partial wakelocks: {fmt_dur(bs['partial_wakelock_s'])}  WiFi Multicast WL: {fmt_dur(bs['wifi_multicast_s'])}  BT scan: {fmt_dur(bs['bt_scan_s'])}  Connectivity changes: {bs['connectivity_changes']}",
        f"Weak signal: {fmt_dur(bs['weak_signal_s'])}  Mobile active: {fmt_dur(bs['mobile_active_s'])} (5G: {fmt_dur(bs['mobile_active_5g_s'])})",
        f"Global power (mAh): {json.dumps(bs['global_power_mah'], ensure_ascii=False)}",
        "",
        "-- Top Apps by Battery Drain (mAh) --",
        *[f"  {a['mah']:6.1f} mAh (screen-off: {a['screen_off_mah']:5.1f})  {a['name']}" for a in bs["top_apps"][:15]],
        "",
        "-- Top Partial Wakelocks --",
        *[f"  {w['dur']:>8s} ({w['count']:3d}x)  {w['app']}  :: {w['tag']}" for w in bs["top_partial_wakelocks"][:12]],
        "",
        "-- Top Kernel Wakelocks --",
        *[f"  {w['dur']:>8s} ({w['count']:4d}x)  {w['name']}" for w in bs["top_kernel_wakelocks"][:8]],
        "",
        "-- Top Wakeup Reasons --",
        *[f"  {w['dur']:>8s} ({w['count']:4d}x)  {w['reason']}" for w in bs["top_wakeup_reasons"][:8]],
        "",
        "-- Top Background Bluetooth Scanners --",
        *[f"  {s['dur']:>8s}  {s['app']}" for s in bs["top_bt_scanners"][:8]],
        "",
        "-- Top Alarm Wakeups --",
        *[f"  {a['wakeups']:4d} wakeups ({a['running']})  {a['pkg']}" for a in summary["alarms"][:12]],
        "",
        "===== MEMORY (RAM & ZRAM) =====",
        f"RAM: {m['used_gb']} GB used / {m['total_gb']} GB total (free: {m['free_gb']} GB, lost: {m['lost_gb']} GB)",
        f"ZRAM: {m['zram_phys_gb']} GB physical for {m['zram_swap_gb']} GB swap (max {m['zram_total_gb']} GB)  RAM Plus setting: {se.get('ram_expand_size', '—')} MB",
        *[f"  {p['mb']:6.1f} MB  {p['name']}" for p in m["top_processes"][:12]],
        "",
        "===== CPU & THERMAL =====",
        f"Load: {c['load1']} / {c['load5']} / {c['load15']}  Thermal status: {c['thermal_status']}  Temps: {json.dumps(c['temps'])}",
        *[f"  {p['cpu_pct']:5.1f}%  {p['name']}" for p in c["top_processes"][:10]],
        "",
        "===== STORAGE =====",
        f"/data: {st['used_gb']} GB used / {st['total_gb']} GB total ({st['free_gb']} GB free, {st['use_pct']}%)",
        f"Breakdown: Apps {st['app_gb']} GB, App Data {st['app_data_gb']} GB, App Cache {st['app_cache_gb']} GB, Photos {st['photos_gb']} GB, Videos {st['videos_gb']} GB, Audio {st['audio_gb']} GB, System {st['system_gb']} GB",
        "-- Top App Caches --",
        *[f"  cache {r['cache_mb']:6.1f} MB (data {r['data_mb']:6.1f} MB)  {r['pkg']}" for r in st["top_cache_apps"][:10]],
        "",
        "===== APPS, DOZE WHITELIST & SETTINGS =====",
        f"Packages: {ap['third_party_count']} third-party, {ap['system_count']} system, {ap['disabled_count']} disabled",
        f"Doze user whitelist ({len(ap['doze_whitelist_user'])}): {', '.join(ap['doze_whitelist_user']) or 'ninguna'}",
        f"Notable enabled bloat ({len(ap['notable_bloat'])}): {', '.join(x['key'] for x in ap['notable_bloat']) or 'ninguno'}",
        f"Sideloaded / non-store apps ({len(ap['sideloaded'])}): {', '.join(x['pkg'] + ' (' + x['installer'] + ')' for x in ap['sideloaded'][:10]) or 'ninguna'}",
        f"Settings: {json.dumps(se, ensure_ascii=False)}",
    ]
    return "\n".join(lines) + "\n"


def collect(serial=None):
    adb = aa.find_adb()
    if not adb:
        raise SystemExit("✘ No se encontró adb.")
    # Determine transport (usb vs wifi)
    devs_out = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, timeout=8).stdout
    serial = aa.pick_serial(adb, serial)
    transport = "wifi" if ":" in serial or "_adb-tls" in serial else "usb"
    for line in devs_out.splitlines()[1:]:
        if line.startswith(serial + " ") and "usb:" in line:
            transport = "usb"

    cmds = {
        "props": [
            "sh", "-c",
            'echo "MODEL=$(getprop ro.product.model)"; '
            'echo "MANUFACTURER=$(getprop ro.product.manufacturer)"; '
            'echo "ANDROID=$(getprop ro.build.version.release)"; '
            'echo "SDK=$(getprop ro.build.version.sdk)"; '
            'echo "ONEUI=$(getprop ro.build.version.oneui)"; '
            'echo "SECURITY_PATCH=$(getprop ro.build.version.security_patch)"; '
            'echo "SOC=$(getprop ro.soc.model)"; '
            'echo "UPTIME=$(uptime)"',
        ],
        "battery": ["dumpsys", "battery"],
        "batterystats": ["dumpsys", "batterystats", "--charged"],
        "meminfo": ["dumpsys", "meminfo"],
        "cpuinfo": ["dumpsys", "cpuinfo"],
        "thermal": ["dumpsys", "thermalservice"],
        "df": ["df", "-k", "/data"],
        "diskstats": ["dumpsys", "diskstats"],
        "alarm": ["dumpsys", "alarm"],
        "deviceidle": ["dumpsys", "deviceidle"],
        "pkgs_uid": ["pm", "list", "packages", "--user", "0", "-U"],
        "pkgs_3rd": ["pm", "list", "packages", "--user", "0", "-3", "-i"],
        "pkgs_sys": ["pm", "list", "packages", "--user", "0", "-s"],
        "pkgs_dis": ["pm", "list", "packages", "--user", "0", "-d"],
        "set_global": ["settings", "list", "global"],
        "set_system": ["settings", "list", "system"],
        "set_secure": ["settings", "list", "secure"],
    }

    raw = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {k: ex.submit(adb_cmd, adb, serial, v, 35 if k == "batterystats" else 20) for k, v in cmds.items()}
        for k, f in futs.items():
            raw[k] = f.result()

    uid_map = parse_uid_map(raw["pkgs_uid"])
    doze_user, doze_sys_count = parse_doze(raw["deviceidle"])
    apps, bloat_items, doze_items = parse_apps(raw["pkgs_3rd"], raw["pkgs_sys"], raw["pkgs_dis"], doze_user)
    apps["doze_system_whitelist_count"] = doze_sys_count

    summary = {
        "collected_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "device": parse_props(raw["props"], serial, transport),
        "battery": parse_battery(raw["battery"]),
        "batterystats": parse_batterystats(raw["batterystats"], uid_map),
        "memory": parse_meminfo(raw["meminfo"]),
        "cpu": parse_cpu_thermal(raw["cpuinfo"], raw["thermal"]),
        "storage": parse_storage(raw["df"], raw["diskstats"]),
        "alarms": parse_alarms(raw["alarm"]),
        "apps": apps,
        "settings": parse_settings(raw["set_global"], raw["set_system"], raw["set_secure"]),
    }

    RUNS.mkdir(parents=True, exist_ok=True)
    LATEST.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d_%H%M")
    snap = RUNS / f"{stamp}.txt"
    snap.write_text(render_text_snapshot(summary))
    (LATEST / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    (LATEST / "bloat-items.json").write_text(json.dumps(bloat_items, indent=2, ensure_ascii=False))
    (LATEST / "doze-items.json").write_text(json.dumps(doze_items, indent=2, ensure_ascii=False))
    print(str(snap))


if __name__ == "__main__":
    serial = sys.argv[2] if len(sys.argv) >= 3 and sys.argv[1] == "--serial" else None
    collect(serial)
