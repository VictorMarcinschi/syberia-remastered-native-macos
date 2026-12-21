#!/usr/bin/env bash
# Stage 5: give your copy's shaders Metal programs (see convert_assets.py).
# Writes <work>/shaders/<Game>_Data/...; tools/make_app.sh uses those files in
# place of the originals. Builds HLSLcc first if needed.
#
#   tools/shaders/convert.sh [--validate] [--only FILE...]
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; REPO="$(cd "$HERE/../.." && pwd)"
[[ -f "$REPO/.work.conf" ]] || { echo "run ./setup.sh first" >&2; exit 1; }
source "$REPO/.work.conf"; WORK="$SYBERIA_WORK"
DATA="$(ls -d "$WORK"/game/*_Data 2>/dev/null | head -1)"
[[ -d "$DATA" ]] || { echo "game not prepared: no *_Data in $WORK/game" >&2; exit 1; }
TOOLS="$WORK/tools/hlslcc"
if [[ ! -x "$TOOLS/hlslcc_tool" || ! -x "$TOOLS/metal_check" \
      || "$HERE/hlslcc_tool.cpp" -nt "$TOOLS/hlslcc_tool" || "$HERE/metal_check.m" -nt "$TOOLS/metal_check" ]] \
   || [[ -n "$(find "$HERE/hlslcc-patches" -newer "$TOOLS/hlslcc_tool" -name '*.patch' 2>/dev/null)" ]]; then
  bash "$HERE/build_hlslcc.sh"
fi
PY="$REPO/.venv/bin/python"
[[ -x "$PY" ]] || PY=python3
exec "$PY" -I "$HERE/convert_assets.py" "$DATA" "$WORK/shaders/$(basename "$DATA")" --tools "$TOOLS" "$@"
