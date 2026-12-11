#!/usr/bin/env python3
"""Android (ADB) telemetry, reports and state module for mac-optimizer."""
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(os.environ.get("MAC_OPTIMIZER_HOME", Path.home() / ".mac-optimizer"))
REPO = Path(__file__).resolve().parent.parent
BIN = REPO / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import android_actions as aa  # noqa: E402
import android_collect as ac  # noqa: E402

ANDROID_BASE = BASE / "android"
REPORTS = ANDROID_BASE / "reports"
STATE = ANDROID_BASE / "state.json"
EXEC_LOG = ANDROID_BASE / "exec.log"
LATEST_SUMMARY = ANDROID_BASE / "latest" / "summary.json"
BACKUP = ANDROID_BASE / "backup"

_LIVE_LOCK = threading.Lock()
_LIVE_CACHE = {"t": 0.0, "v": None}
_PROPS_CACHE = {}  # serial -> props dict


def ensure_dirs():
    for d in (ANDROID_BASE / "runs", REPORTS, ANDROID_BASE / "latest", BACKUP):
        d.mkdir(parents=True, exist_ok=True)
    prot = ANDROID_BASE / "protected-packages.txt"
    ex = REPO / "config" / "protected-android-packages.example.txt"
    if not prot.exists() and ex.exists():
        prot.write_text(ex.read_text())


def list_devices():
    adb = aa.find_adb()
    if not adb:
        return None, []
    try:
        out = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return adb, []
    devs = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        kv = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
        transport = "usb" if "usb" in kv else ("wifi" if ":" in serial or "_adb-tls" in serial else "usb")
        devs.append({
            "serial": serial,
            "state": state,
            "model": (kv.get("model") or "").replace("_", " "),
            "product": kv.get("product") or "",
            "transport": transport,
        })
    return adb, devs


def last_summary():
    try:
        return json.loads(LATEST_SUMMARY.read_text())
    except (OSError, ValueError):
        return None


def list_backups(limit=8):
    if not BACKUP.exists():
        return []
    out = []
    for p in sorted(BACKUP.glob("android-*.sh"), reverse=True)[:limit]:
        out.append({"name": p.name, "path": str(p), "mtime": p.stat().st_mtime})
    return out


def _device_props(adb, serial, transport):
    cached = _PROPS_CACHE.get(serial)
    if cached:
        return cached
    raw = ac.adb_cmd(adb, serial, [
        "sh", "-c",
        'echo "MODEL=$(getprop ro.product.model)"; '
        'echo "MANUFACTURER=$(getprop ro.product.manufacturer)"; '
        'echo "ANDROID=$(getprop ro.build.version.release)"; '
        'echo "SDK=$(getprop ro.build.version.sdk)"; '
        'echo "ONEUI=$(getprop ro.build.version.oneui)"; '
        'echo "SECURITY_PATCH=$(getprop ro.build.version.security_patch)"; '
        'echo "SOC=$(getprop ro.soc.model)"',
    ], timeout=6)
    props = ac.parse_props(raw, serial, transport)
    if props.get("model"):
        _PROPS_CACHE[serial] = props
    return props


def live(force=False):
    ensure_dirs()
    with _LIVE_LOCK:
        if not force and _LIVE_CACHE["v"] and time.time() - _LIVE_CACHE["t"] < 10:
            return _LIVE_CACHE["v"]

    adb, devs = list_devices()
    summary = last_summary()
    backups = list_backups()

    if not adb:
        res = {
            "ts": time.time(),
            "connected": False,
            "adb_found": False,
            "devices": [],
            "reason": "No se encontró adb. Instálalo con: brew install --cask android-platform-tools",
            "last_summary": summary,
            "backups": backups,
        }
        with _LIVE_LOCK:
            _LIVE_CACHE.update(t=time.time(), v=res)
        return res

    ready = [d for d in devs if d["state"] == "device"]
    if not ready:
        unauth = [d for d in devs if d["state"] == "unauthorized"]
        reason = (
            "Dispositivo detectado pero sin autorizar: acepta el diálogo de Depuración USB en el celular."
            if unauth else "Conecta tu Android por USB (o Depuración inalámbrica) para ver métricas en vivo y ejecutar acciones."
        )
        res = {
            "ts": time.time(),
            "connected": False,
            "adb_found": True,
            "devices": devs,
            "reason": reason,
            "last_summary": summary,
            "backups": backups,
        }
        with _LIVE_LOCK:
            _LIVE_CACHE.update(t=time.time(), v=res)
        return res

    dev = ready[0]
    serial = dev["serial"]
    cmds = {
        "battery": ["dumpsys", "battery"],
        "meminfo": ["dumpsys", "meminfo"],
        "cpuinfo": ["dumpsys", "cpuinfo"],
        "thermal": ["dumpsys", "thermalservice"],
        "df": ["df", "-k", "/data"],
    }
    raw = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        f_props = ex.submit(_device_props, adb, serial, dev["transport"])
        futs = {k: ex.submit(ac.adb_cmd, adb, serial, v, 8) for k, v in cmds.items()}
        props = f_props.result()
        for k, f in futs.items():
            raw[k] = f.result()

    batt = ac.parse_battery(raw["battery"])
    mem = ac.parse_meminfo(raw["meminfo"])
    cpu = ac.parse_cpu_thermal(raw["cpuinfo"], raw["thermal"])
    storage = ac.parse_storage(raw["df"], "")
    if summary and summary.get("storage"):
        for k in ("app_gb", "app_data_gb", "app_cache_gb", "photos_gb", "videos_gb", "audio_gb", "system_gb", "other_gb", "top_cache_apps"):
            storage[k] = summary["storage"].get(k)

    res = {
        "ts": time.time(),
        "connected": True,
        "adb_found": True,
        "devices": devs,
        "device": props,
        "battery": batt,
        "memory": mem,
        "cpu": cpu,
        "storage": storage,
        "last_summary": summary,
        "backups": backups,
    }
    with _LIVE_LOCK:
        _LIVE_CACHE.update(t=time.time(), v=res)
    return res


def load_state():
    ensure_dirs()
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {"findings": {}}


def set_status(finding_id, status, note=""):
    state = load_state()
    state.setdefault("findings", {})[finding_id] = {
        "status": status, "note": note, "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}
    STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    return state


def items_done(finding_id, keys):
    state = load_state()
    state.setdefault("items_done", {}).setdefault(finding_id, {}).update(dict.fromkeys(keys, time.time()))
    STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False))


def list_reports():
    ensure_dirs()
    out = []
    for p in sorted(REPORTS.glob("*.json"), reverse=True):
        try:
            r = json.loads(p.read_text())
            out.append({
                "id": p.stem,
                "date": r.get("date"),
                "summary": r.get("summary"),
                "device": r.get("device", {}),
                "metrics": r.get("metrics", {}),
            })
        except ValueError:
            continue
    return out


def finding_items(finding):
    raw = finding.get("items_file")
    if not raw:
        return None
    path = Path(os.path.expanduser(raw)).resolve()
    if not path.is_relative_to(ANDROID_BASE.resolve()):
        return []
    try:
        items, scanned = json.loads(path.read_text()), path.stat().st_mtime
    except (OSError, ValueError):
        return []
    done = {k for k, t in load_state().get("items_done", {}).get(finding["id"], {}).items() if t >= scanned}
    return [{**i, "done": i["key"] in done} for i in items
            if isinstance(i, dict) and re.fullmatch(r"[\w.-]+(/[\w.-]+)?", str(i.get("key", "")))]


def with_items(report):
    for f in report.get("findings", []):
        items = finding_items(f)
        if items is not None:
            f["items"] = items
    return report


def get_report(report_id):
    if not re.fullmatch(r"[\w-]+", report_id or ""):
        return None
    p = REPORTS / f"{report_id}.json"
    if not p.exists():
        return None
    return with_items(json.loads(p.read_text()))


def reset_batterystats():
    adb, devs = list_devices()
    if not adb:
        return 400, {"error": "No se encontró adb"}
    ready = [d for d in devs if d["state"] == "device"]
    if not ready:
        return 400, {"error": "No hay ningún dispositivo Android conectado"}
    r = subprocess.run([sys.executable, str(BIN / "android_actions.py"), "--serial", ready[0]["serial"], "reset-batterystats"],
                       capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        return 500, {"error": (r.stdout + " " + r.stderr).strip() or "Error al resetear batterystats"}
    return 200, {"ok": True, "message": r.stdout.strip(), "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
