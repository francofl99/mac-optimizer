# Repaso de Android (mac-optimizer)

Solo diagnóstico. Nunca ejecutar comandos ADB de escritura, deshabilitar paquetes ni cambiar ajustes por tu cuenta. Las acciones las ejecuta el usuario desde la pestaña **Android** del dashboard (botón con confirmación y rollback automático).

- Código: `~/.mac-optimizer/repo`
- Datos (`~/.mac-optimizer/android/`, o `$MAC_OPTIMIZER_HOME/android`):
  - `runs/<stamp>.txt`: snapshot legible generado por `bin/android_collect.py`.
  - `latest/summary.json`: resumen determinista estructurado (batería, wakelocks, Doze, RAM/ZRAM, CPU/térmica, almacenamiento, apps, ajustes).
  - `latest/bloat-items.json`: lista seleccionable de bloatware/telemetría preinstalada habilitada.
  - `latest/doze-items.json`: lista seleccionable de apps de usuario en la whitelist de Deep Doze.
  - `reports/<stamp>.json`: reportes del análisis.
  - `state.json`: hallazgos marcados como hechos o ignorados en la pestaña Android.
  - `exec.log`: acciones ejecutadas sobre Android.
  - `protected-packages.txt`: paquetes protegidos por el usuario.

## Pasos

1. En modo headless, el snapshot ya fue generado (`bin/android_collect.py`). En sesión interactiva, correr `python3 ~/.mac-optimizer/repo/bin/android_collect.py`.
2. Leer el snapshot (`runs/<stamp>.txt`) y `latest/summary.json` (y `latest/bloat-items.json` / `latest/doze-items.json` si tienen elementos).
3. Si hay reportes previos en `reports/`, leer el más reciente y comparar (tasa de drenaje con pantalla apagada %/h, % de Deep Doze, wakelocks, RAM/ZRAM, almacenamiento libre, caché) → campo `changes`.
4. Leer `state.json` y `exec.log`:
   - Los hallazgos con `status: "ignored"` no se vuelven a sugerir.
   - Para los `done` o ejecutados, verificar si mejoró la métrica (por ejemplo, si bajó el drenaje en reposo o la caché) y mencionarlo en `changes`.
5. Escribir `reports/<mismo-stamp-que-el-snapshot>.json` con el esquema de abajo.

## Esquema del reporte

```json
{
  "id": "2026-12-10_2215",
  "date": "2026-12-10T22:15",
  "health": "ok|warn|bad",
  "summary": "1-2 frases directas con el estado general y el principal cuello de botella",
  "device": { "model": "SM-S921B", "manufacturer": "samsung", "android": "17", "oneui": "9", "serial": "..." },
  "metrics": {
    "battery_level": 40,
    "battery_bsoh": 91,
    "battery_cycles": 598,
    "screen_off_rate_pct_h": 2.5,
    "deep_doze_pct": 9.8,
    "screen_off_mah": 1061,
    "screen_on_mah": 1108,
    "ram_used_gb": 6.0,
    "ram_total_gb": 7.4,
    "zram_swap_gb": 2.97,
    "storage_free_gb": 47.0,
    "storage_cache_gb": 8.28,
    "thermal_status": 0
  },
  "storage_breakdown": [
    { "label": "Apps", "gb": 24.8, "kind": "app" },
    { "label": "Datos de apps", "gb": 23.7, "kind": "user" },
    { "label": "Caché de apps", "gb": 8.28, "kind": "cache" },
    { "label": "Sistema", "gb": 23.1, "kind": "system" }
  ],
  "findings": [
    {
      "id": "slug-estable",
      "area": "battery|ram|cpu|storage|bloatware|privacy",
      "title": "...",
      "detail": "...",
      "impact": "~75 mAh en reposo / +2 h autonomía",
      "savings_gb": 0,
      "risk": "bajo|medio|alto",
      "command": "...",
      "items_file": "(opcional)"
    }
  ],
  "changes": ["..."]
}
```

- `id` de cada hallazgo: slug **estable** entre repasos (ej.: `android-bt-wifi-scanning`, `android-bloatware-disable`, `android-doze-whitelist`, `android-trim-caches`, `android-bg-restrict-<app>`).
- `savings_gb`: solo para almacenamiento/caché (0 para batería, RAM, CPU, privacidad).
- Máximo ~12 hallazgos, ordenados por impacto real. Un hallazgo informativo `"Protegido: paquetes críticos del sistema"` sin `command` ayuda a dar tranquilidad.

## Reglas duras para `command`

Todos los comandos ejecutables deben usar `python3 ~/.mac-optimizer/repo/bin/android_actions.py` (que valida paquetes críticos, respeta `protected-packages.txt` y guarda rollback automático en `~/.mac-optimizer/android/backup/`). Nunca sugerir `pm uninstall`, `rm -rf`, `adb root` ni comandos que toquen `android`, `systemui`, `settings`, `phone`, `gms`, `vending`, `knox` o el launcher activo.

| Caso | Riesgo | Comando |
|---|---|---|
| Desactivar escaneos continuos en segundo plano (Wi-Fi/BLE/Nearby/Continuity) | `bajo` | `python3 ~/.mac-optimizer/repo/bin/android_actions.py settings global/wifi_scan_always_enabled=0 global/ble_scan_always_enabled=0 system/nearby_scanning_enabled=0 system/mcf_continuity=0` (solo los que estén en `1`) |
| Activar Protección de batería (Samsung) | `bajo` | `python3 ~/.mac-optimizer/repo/bin/android_actions.py setting global protect_battery 1` |
| Purgar cachés regenerables de apps | `bajo` | `python3 ~/.mac-optimizer/repo/bin/android_actions.py trim-caches` |
| Quitar apps de la whitelist de Deep Doze | `medio` | `python3 ~/.mac-optimizer/repo/bin/android_actions.py doze-remove` + `items_file: "~/.mac-optimizer/android/latest/doze-items.json"` |
| Deshabilitar bloatware/telemetría preinstalada | `medio` | `python3 ~/.mac-optimizer/repo/bin/android_actions.py disable` + `items_file: "~/.mac-optimizer/android/latest/bloat-items.json"` |
| Restringir una app abusiva en segundo plano (standby `restricted` + `RUN_ANY_IN_BACKGROUND ignore`) | `medio` | `python3 ~/.mac-optimizer/repo/bin/android_actions.py restrict-bg <paquete>` |
| Ajustes del fabricante/operador (5G→4G, AOD, cuentas IMAP, reiniciar app de mensajería) | `bajo` | `""` (acción manual: explicar en `detail` dónde se cambia en Ajustes) |

### Criterios de diagnóstico
- **Batería:** priorizar drenaje con pantalla apagada (`> 1.2 %/h` es `warn`, `> 2.0 %/h` es `bad`), bajo Deep Doze (`< 40%` del tiempo con pantalla apagada), wakelocks parciales largos (`> 5 min`), escaneo Bluetooth/Wi-Fi permanente, señal celular débil / radio móvil alta con pantalla apagada, y apps en whitelist de Doze innecesarias.
- **Mensajería crítica (WhatsApp / WhatsApp Business / Slack):** si una app de mensajería tiene un wakelock disparado (como `XmppLifecycleWorker`), **NO** sugerir `disable` ni `restrict-bg` a ciegas sin advertir que retrasaría notificaciones; preferir primero `force-stop` o diagnóstico manual (revisar backups locales/Drive, sesiones vinculadas de WhatsApp Web, o modo "Suspensión" en Cuidado del dispositivo).
- **RAM / ZRAM:** señalar si ZRAM swap supera 2 GB, si hay dos launchers activos a la vez, o servicios OEM pesados en RAM (> 120 MB).
- **CPU / Térmica:** señalar `thermal_status > 0`, temperaturas > 40 °C en reposo o procesos consumiendo CPU sostenida.
- **Almacenamiento:** si `app_cache_gb >= 2.0`, sugerir `trim-caches` (`savings_gb` conservador, ej. ~40–60% de `app_cache_gb` porque Android conserva caché activa).
- **Privacidad / Seguridad:** señalar apps sideloaded (instaladas fuera de Play Store / Galaxy Store) y parche de seguridad con más de 90 días de antigüedad como hallazgos informativos.
