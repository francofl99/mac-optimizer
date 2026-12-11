#!/usr/bin/env python3
"""Safe, reversible ADB actions for mac-optimizer's Android tab.

Every mutating action validates packages against critical system rules and
~/.mac-optimizer/android/protected-packages.txt, and writes a rollback script
under ~/.mac-optimizer/android/backup/ before applying changes.
"""
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(os.environ.get("MAC_OPTIMIZER_HOME", Path.home() / ".mac-optimizer")) / "android"
BACKUP = BASE / "backup"
PROTECTED_FILE = BASE / "protected-packages.txt"

PKG_RE = re.compile(r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)+$")

# Hardcoded critical packages/prefixes that must NEVER be disabled or restricted.
CRITICAL_PATTERNS = (
    "android",
    "com.android.systemui",
    "com.android.settings",
    "com.android.phone",
    "com.android.shell",
    "com.android.bluetooth",
    "com.android.wifi*",
    "com.android.networkstack*",
    "com.android.permissioncontroller",
    "com.android.packageinstaller",
    "com.android.providers.*",
    "com.android.vending",
    "com.android.inputmethod*",
    "com.google.android.gms",
    "com.google.android.gsf",
    "com.google.android.webview",
    "com.google.android.permissioncontroller",
    "com.google.android.packageinstaller",
    "com.google.android.networkstack*",
    "com.google.android.ext.services",
    "com.sec.android.app.launcher",
    "com.sec.imsservice",
    "com.sec.epdg",
    "com.samsung.android.biometrics.*",
    "com.samsung.android.knox.*",
    "com.samsung.android.honeyboard",
    "com.samsung.android.incallui",
    "com.samsung.android.dialer",
    "com.samsung.android.messaging",
    "com.samsung.android.lool",
    "com.samsung.android.sdhms",
)

# Whitelisted safe settings: (namespace, key) -> allowed values
SAFE_SETTINGS = {
    ("global", "wifi_scan_always_enabled"): {"0", "1"},
    ("global", "ble_scan_always_enabled"): {"0", "1"},
    ("global", "protect_battery"): {"0", "1", "2"},
    ("global", "adaptive_battery_management_enabled"): {"0", "1"},
    ("global", "low_power"): {"0", "1"},
    ("system", "nearby_scanning_enabled"): {"0", "1"},
    ("system", "mcf_continuity"): {"0", "1"},
    ("system", "aod_mode"): {"0", "1"},
    ("system", "aod_tap_to_show_mode"): {"0", "1"},
    ("secure", "refresh_rate_mode"): {"0", "1", "2"},
}


def find_adb():
    env = os.environ.get("ANDROID_ADB")
    candidates = [
        env,
        shutil.which("adb"),
        str(Path.home() / "Library/Android/sdk/platform-tools/adb"),
        "/opt/homebrew/bin/adb",
        "/usr/local/bin/adb",
    ]
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return None


def pick_serial(adb, wanted=None):
    out = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, timeout=8).stdout
    ready = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            ready.append(parts[0])
    if wanted:
        if wanted in ready:
            return wanted
        raise SystemExit(f"✘ Dispositivo {wanted} no conectado (disponibles: {', '.join(ready) or 'ninguno'})")
    if not ready:
        raise SystemExit("✘ No hay ningún dispositivo Android conectado por ADB (verifica Depuración USB y autorización).")
    return ready[0]


def adb_shell(adb, serial, args, timeout=20):
    return subprocess.run([adb, "-s", serial, "shell", *args], capture_output=True, text=True, timeout=timeout)


def user_protected_patterns():
    if not PROTECTED_FILE.exists():
        return []
    pats = []
    for line in PROTECTED_FILE.read_text(errors="ignore").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            pats.append(s)
    return pats


def check_package(pkg, allow_critical=False):
    if not PKG_RE.match(pkg):
        return False, "nombre de paquete inválido"
    if not allow_critical:
        for pat in CRITICAL_PATTERNS:
            if fnmatch.fnmatch(pkg, pat):
                return False, f"paquete crítico del sistema ({pat})"
        for pat in user_protected_patterns():
            if fnmatch.fnmatch(pkg, pat):
                return False, f"protegido en protected-packages.txt ({pat})"
    return True, ""


def write_rollback(adb, serial, tag, cmds):
    if not cmds:
        return None
    BACKUP.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d_%H%M%S")
    path = BACKUP / f"android-{tag}-{stamp}.sh"
    lines = [
        "#!/bin/bash",
        f"# Rollback automático generado por mac-optimizer ({stamp}) para {serial}",
        f'ADB="{adb}"',
        f'SERIAL="{serial}"',
        'set -u',
        "",
        *[f'"$ADB" -s "$SERIAL" shell {c}' for c in cmds],
        "",
    ]
    path.write_text("\n".join(lines))
    path.chmod(0o700)
    return path


def cmd_restrict_bg(adb, serial, pkgs):
    rollback = []
    errors = 0
    for pkg in pkgs:
        ok, why = check_package(pkg)
        if not ok:
            print(f"⊘ {pkg}: omitido ({why})")
            continue
        prev_bucket = adb_shell(adb, serial, ["am", "get-standby-bucket", pkg]).stdout.strip()
        r1 = adb_shell(adb, serial, ["am", "set-standby-bucket", pkg, "restricted"])
        r2 = adb_shell(adb, serial, ["cmd", "appops", "set", "--user", "0", pkg, "RUN_ANY_IN_BACKGROUND", "ignore"])
        if r1.returncode == 0 and r2.returncode == 0:
            restore_b = prev_bucket if prev_bucket.isdigit() else "active"
            rollback.append(f"am set-standby-bucket {shlex.quote(pkg)} {restore_b}")
            rollback.append(f"cmd appops set --user 0 {shlex.quote(pkg)} RUN_ANY_IN_BACKGROUND allow")
            print(f"✔ {pkg}: restringido en segundo plano (bucket=restricted, RUN_ANY_IN_BACKGROUND=ignore)")
        else:
            errors += 1
            print(f"✘ {pkg}: error ({(r1.stderr or r2.stderr or r1.stdout or r2.stdout).strip()})")
    rb = write_rollback(adb, serial, "restrict-bg", rollback)
    if rb:
        print(f"↩ Rollback guardado en: {rb}")
    return 1 if errors and not rollback else 0


def cmd_unrestrict_bg(adb, serial, pkgs):
    errors = 0
    for pkg in pkgs:
        ok, why = check_package(pkg, allow_critical=True)
        if not ok:
            print(f"⊘ {pkg}: omitido ({why})")
            continue
        r1 = adb_shell(adb, serial, ["am", "set-standby-bucket", pkg, "active"])
        r2 = adb_shell(adb, serial, ["cmd", "appops", "set", "--user", "0", pkg, "RUN_ANY_IN_BACKGROUND", "allow"])
        if r1.returncode == 0 and r2.returncode == 0:
            print(f"✔ {pkg}: restaurado en segundo plano")
        else:
            errors += 1
            print(f"✘ {pkg}: error ({(r1.stderr or r2.stderr).strip()})")
    return 1 if errors else 0


def cmd_doze_remove(adb, serial, pkgs):
    rollback = []
    errors = 0
    for pkg in pkgs:
        ok, why = check_package(pkg)
        if not ok:
            print(f"⊘ {pkg}: omitido ({why})")
            continue
        r = adb_shell(adb, serial, ["dumpsys", "deviceidle", "whitelist", f"-{pkg}"])
        if r.returncode == 0:
            rollback.append(f"dumpsys deviceidle whitelist +{shlex.quote(pkg)}")
            print(f"✔ {pkg}: quitado de la whitelist de Doze")
        else:
            errors += 1
            print(f"✘ {pkg}: error ({(r.stderr or r.stdout).strip()})")
    rb = write_rollback(adb, serial, "doze-remove", rollback)
    if rb:
        print(f"↩ Rollback guardado en: {rb}")
    return 1 if errors and not rollback else 0


def cmd_disable(adb, serial, pkgs):
    rollback = []
    errors = 0
    for pkg in pkgs:
        ok, why = check_package(pkg)
        if not ok:
            print(f"⊘ {pkg}: omitido ({why})")
            continue
        r = adb_shell(adb, serial, ["pm", "disable-user", "--user", "0", pkg])
        if r.returncode == 0 and "disabled" in (r.stdout + r.stderr).lower():
            rollback.append(f"pm enable --user 0 {shlex.quote(pkg)}")
            print(f"✔ {pkg}: deshabilitado para usuario 0")
        else:
            errors += 1
            print(f"✘ {pkg}: no se pudo deshabilitar ({(r.stdout + ' ' + r.stderr).strip()})")
    rb = write_rollback(adb, serial, "disable", rollback)
    if rb:
        print(f"↩ Rollback guardado en: {rb}")
    return 1 if errors and not rollback else 0


def cmd_enable(adb, serial, pkgs):
    errors = 0
    for pkg in pkgs:
        ok, why = check_package(pkg, allow_critical=True)
        if not ok:
            print(f"⊘ {pkg}: omitido ({why})")
            continue
        r = adb_shell(adb, serial, ["pm", "enable", "--user", "0", pkg])
        if r.returncode == 0:
            print(f"✔ {pkg}: habilitado")
        else:
            errors += 1
            print(f"✘ {pkg}: error ({(r.stdout + ' ' + r.stderr).strip()})")
    return 1 if errors else 0


def cmd_force_stop(adb, serial, pkgs):
    for pkg in pkgs:
        ok, why = check_package(pkg)
        if not ok:
            print(f"⊘ {pkg}: omitido ({why})")
            continue
        r = adb_shell(adb, serial, ["am", "force-stop", pkg])
        if r.returncode == 0:
            print(f"✔ {pkg}: detenido")
        else:
            print(f"✘ {pkg}: error ({(r.stdout + ' ' + r.stderr).strip()})")
    return 0


def cmd_trim_caches(adb, serial):
    before = adb_shell(adb, serial, ["df", "-k", "/data"]).stdout
    # Android's `pm trim-caches <target_free_space>` only trims when free space is below the target,
    # so pass a target larger than /data (999G) to actually purge regenerable caches safely.
    r = adb_shell(adb, serial, ["pm", "trim-caches", "999G"], timeout=60)
    after = adb_shell(adb, serial, ["df", "-k", "/data"]).stdout
    if r.returncode != 0:
        print(f"✘ pm trim-caches falló: {(r.stdout + ' ' + r.stderr).strip()}")
        return 1

    def avail_mb(df_out):
        for line in df_out.splitlines()[1:]:
            p = line.split()
            if len(p) >= 4 and p[3].isdigit():
                return int(p[3]) / 1024
        return None

    b, a = avail_mb(before), avail_mb(after)
    if b is not None and a is not None:
        freed = max(0.0, a - b)
        print(f"✔ Cachés del sistema depuradas (~{freed:.0f} MB liberados en /data; diskstats puede tardar unos minutos en reflejarlo)")
    else:
        print("✔ Cachés del sistema depuradas (pm trim-caches 999G)")
    return 0


def cmd_setting(adb, serial, ns, key, val):
    allowed = SAFE_SETTINGS.get((ns, key))
    if not allowed:
        raise SystemExit(f"✘ Ajuste no permitido por seguridad: {ns}/{key}")
    if val not in allowed:
        raise SystemExit(f"✘ Valor inválido para {ns}/{key}: {val} (permitidos: {', '.join(sorted(allowed))})")
    prev = adb_shell(adb, serial, ["settings", "get", ns, key]).stdout.strip()
    r = adb_shell(adb, serial, ["settings", "put", ns, key, val])
    if r.returncode != 0:
        raise SystemExit(f"✘ Error aplicando {ns}/{key}={val}: {(r.stdout + ' ' + r.stderr).strip()}")
    if prev and prev != "null":
        rb_cmd = f"settings put {ns} {key} {shlex.quote(prev)}"
    else:
        rb_cmd = f"settings delete {ns} {key}"
    rb = write_rollback(adb, serial, f"setting-{key}", [rb_cmd])
    print(f"✔ {ns}/{key}: {prev or 'null'} → {val}")
    if rb:
        print(f"↩ Rollback guardado en: {rb}")
    return 0


def cmd_settings_batch(adb, serial, pairs):
    rollback = []
    errors = 0
    for item in pairs:
        parts = item.split("=", 1)
        if len(parts) != 2 or "/" not in parts[0]:
            print(f"⊘ {item}: formato inválido (esperado namespace/key=val)")
            errors += 1
            continue
        ns, key = parts[0].split("/", 1)
        val = parts[1]
        allowed = SAFE_SETTINGS.get((ns, key))
        if not allowed or val not in allowed:
            print(f"⊘ {ns}/{key}={val}: ajuste o valor no permitido")
            errors += 1
            continue
        prev = adb_shell(adb, serial, ["settings", "get", ns, key]).stdout.strip()
        r = adb_shell(adb, serial, ["settings", "put", ns, key, val])
        if r.returncode == 0:
            rb_cmd = f"settings put {ns} {key} {shlex.quote(prev)}" if prev and prev != "null" else f"settings delete {ns} {key}"
            rollback.append(rb_cmd)
            print(f"✔ {ns}/{key}: {prev or 'null'} → {val}")
        else:
            errors += 1
            print(f"✘ {ns}/{key}: error ({(r.stdout + ' ' + r.stderr).strip()})")
    rb = write_rollback(adb, serial, "settings", rollback)
    if rb:
        print(f"↩ Rollback guardado en: {rb}")
    return 1 if errors and not rollback else 0


def cmd_reset_batterystats(adb, serial):
    r = adb_shell(adb, serial, ["dumpsys", "batterystats", "--reset"])
    if r.returncode != 0:
        raise SystemExit(f"✘ No se pudo resetear batterystats: {(r.stdout + ' ' + r.stderr).strip()}")
    print("✔ Estadísticas de batería reiniciadas (dumpsys batterystats --reset).")
    print("  Desconecta el celular y vuelve a correr un repaso tras 8-24 h para medir el drenaje limpio.")
    return 0


def main():
    args = sys.argv[1:]
    serial = None
    if len(args) >= 2 and args[0] == "--serial":
        serial = args[1]
        args = args[2:]
    if not args:
        raise SystemExit(
            "Uso: android_actions.py [--serial ID] <restrict-bg|unrestrict-bg|doze-remove|disable|enable|force-stop|trim-caches|setting|settings|reset-batterystats> [args...]"
        )
    adb = find_adb()
    if not adb:
        raise SystemExit("✘ No se encontró adb. Instálalo con: brew install --cask android-platform-tools")
    serial = pick_serial(adb, serial)
    op, rest = args[0], args[1:]
    if op == "restrict-bg":
        sys.exit(cmd_restrict_bg(adb, serial, rest))
    if op == "unrestrict-bg":
        sys.exit(cmd_unrestrict_bg(adb, serial, rest))
    if op == "doze-remove":
        sys.exit(cmd_doze_remove(adb, serial, rest))
    if op == "disable":
        sys.exit(cmd_disable(adb, serial, rest))
    if op == "enable":
        sys.exit(cmd_enable(adb, serial, rest))
    if op == "force-stop":
        sys.exit(cmd_force_stop(adb, serial, rest))
    if op == "trim-caches":
        sys.exit(cmd_trim_caches(adb, serial))
    if op == "setting" and len(rest) == 3:
        sys.exit(cmd_setting(adb, serial, rest[0], rest[1], rest[2]))
    if op == "settings" and rest:
        sys.exit(cmd_settings_batch(adb, serial, rest))
    if op == "reset-batterystats":
        sys.exit(cmd_reset_batterystats(adb, serial))
    raise SystemExit(f"✘ Acción desconocida o argumentos inválidos: {op}")


if __name__ == "__main__":
    main()
