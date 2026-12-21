#!/usr/bin/env bash
# syberia-native setup
#
# Takes YOUR copy of Syberia - Remastered (the GOG offline installer folder, or
# an already-installed game folder) and prepares a work directory OUTSIDE this
# repository. Nothing from the game is ever written inside the repo.
#
#   ./setup.sh "/path/to/Syberia Remastered" [--work DIR] [--force] [--isa]
#
# Default work dir: ~/Library/Application Support/SyberiaNative
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="${HOME}/Library/Application Support/SyberiaNative"
FORCE=0
ISA=0
SRC=""

die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }

usage() {
  sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --work)  WORK="${2:?--work needs a directory}"; shift 2 ;;
    --force) FORCE=1; shift ;;
    --isa)   ISA=1; shift ;;
    -h|--help) usage 0 ;;
    -*) die "unknown option: $1" ;;
    *)  [[ -z "$SRC" ]] || die "only one game source path is accepted"; SRC="$1"; shift ;;
  esac
done
[[ -n "$SRC" ]] || usage 1
[[ -d "$SRC" ]] || die "not a folder: $SRC"
SRC="$(cd "$SRC" && pwd)"
mkdir -p "$WORK"
WORK="$(cd "$WORK" && pwd)"

# --- guard: the work dir must never be inside the repo ---------------------
case "$WORK/" in
  "$REPO/"*) die "work dir must be outside the repository ($REPO)";;
esac

# --- host checks -------------------------------------------------------------
[[ "$(uname -s)" == "Darwin" ]] || die "macOS only"
[[ "$(uname -m)" == "arm64"  ]] || die "Apple Silicon (arm64) only"

GAME="$WORK/game"

# --- identify the input (always, even if the game is already prepared) -------
if [[ -f "$SRC/SyberiaHD.exe" && -d "$SRC/SyberiaHD_Data" ]]; then
  MODE=installed
else
  MODE=installer
  shopt -s nullglob
  installers=("$SRC"/setup_syberia_-_remastered_*.exe)
  shopt -u nullglob
  [[ ${#installers[@]} -ge 1 ]] || die "no GOG installer (setup_syberia_-_remastered_*.exe) or installed game found in $SRC"
  [[ ${#installers[@]} -eq 1 ]] || die "several installers found in $SRC; keep only one setup_*.exe and its .bin parts"
  INSTALLER="${installers[0]}"
  # The patch_*.exe files only upgrade old installs; a current setup_*.exe is complete.
fi

if [[ -e "$GAME" && $FORCE -eq 0 ]]; then
  info "game already prepared at: $GAME (use --force to redo)"
else
  rm -rf "$GAME" "$WORK/staging"

  if [[ $MODE == installed ]]; then
    # ---- input is an installed game: reference it, don't copy 12 GB -------
    info "found an installed game in $SRC"
    ln -s "$SRC" "$GAME"
  else
    # ---- input is the GOG offline installer -------------------------------
    info "installer: $(basename "$INSTALLER")"

    if ! command -v innoextract >/dev/null; then
      command -v brew >/dev/null || die "innoextract is required (brew install innoextract)"
      info "installing innoextract with Homebrew"
      brew install innoextract
    fi

    need_kb=$((16 * 1024 * 1024))
    free_kb=$(df -k "$WORK" | awk 'NR==2{print $4}')
    [[ $free_kb -ge $need_kb ]] || die "need ~16 GB free in $WORK (have $((free_kb/1024/1024)) GB)"

    info "verifying installer checksums (innoextract --test)"
    innoextract --test --silent "$INSTALLER" || die "installer is damaged or incomplete (check the .bin parts)"

    info "extracting game files (this takes several minutes)"
    mkdir -p "$WORK/staging"
    innoextract --extract --exclude-temp --silent --progress=1 \
      --output-dir "$WORK/staging" "$INSTALLER"
    # Keep only the game; drop installer-only redistributables.
    rm -rf "$WORK/staging/__redist" "$WORK/staging/commonappdata" "$WORK/staging/app"
    mv "$WORK/staging" "$GAME"
  fi
fi

# --- sanity check the game -------------------------------------------------
for f in SyberiaHD.exe GameAssembly.dll UnityPlayer.dll \
         SyberiaHD_Data/il2cpp_data/Metadata/global-metadata.dat \
         SyberiaHD_Data/globalgamemanagers; do
  [[ -e "$GAME/$f" ]] || die "missing $f in $GAME — is this Syberia - Remastered?"
done
info "game files OK"

# Remember where the work dir is for later stages (file is git-ignored).
printf 'SYBERIA_WORK=%q\n' "$WORK" > "$REPO/.work.conf"

# --- analysis ------------------------------------------------------------
args=("$GAME" --out "$WORK/analysis")
[[ $ISA -eq 1 ]] && args+=(--isa)
info "analysing the game binaries"
python3 -I "$REPO/tools/analyze.py" "${args[@]}"

info "done. Report: $WORK/analysis/report.md"
