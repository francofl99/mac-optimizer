#!/bin/bash
# Headless Android repaso: deterministic ADB collection, then Claude writes the report.
# Claude only gets read access plus write access to android/reports/: it can never run ADB mutations.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$HERE")"
DATA="${MAC_OPTIMIZER_HOME:-$HOME/.mac-optimizer}"
ADATA="$DATA/android"
mkdir -p "$ADATA/reports"

echo "→ Recolectando diagnóstico de Android vía ADB…"
SNAP="$(python3 "$HERE/android_collect.py" "$@")"
STAMP="$(basename "$SNAP" .txt)"
REPORT="$ADATA/reports/$STAMP.json"
echo "→ Snapshot: $SNAP"

PROMPT="Modo headless del repaso de Android de mac-optimizer. Las instrucciones están en $REPO/skill/ANDROID.md: léelas y sigue los pasos desde el 2 en adelante.
El snapshot ya fue generado: $SNAP (y $ADATA/latest/summary.json, $ADATA/latest/bloat-items.json, $ADATA/latest/doze-items.json).
Escribe el reporte en $REPORT respetando exactamente el esquema de ANDROID.md.
No ejecutes comandos ADB ni acciones de limpieza; solo lee archivos y escribe el reporte.
Al terminar, responde con una sola línea: el campo summary del reporte."

echo "→ Claude analizando…"
cd "$ADATA"
claude -p "$PROMPT" \
  --permission-mode dontAsk \
  --allowedTools "Read" "Glob" "Grep" "Edit(/$ADATA/reports/**)" \
  --add-dir "$REPO" \
  --no-session-persistence \
  ${MAC_OPTIMIZER_MODEL:+--model "$MAC_OPTIMIZER_MODEL"}

python3 -c "import json,sys; json.load(open(sys.argv[1]))" "$REPORT" || { echo "✘ El reporte no existe o no es JSON válido: $REPORT"; exit 1; }
echo "✔ Reporte Android: $REPORT"
osascript -e "display notification \"Reporte Android listo en http://localhost:${MAC_OPTIMIZER_PORT:-8765}\" with title \"mac-optimizer\"" 2>/dev/null || true
