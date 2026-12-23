#!/usr/bin/env bash
# One-shot install: from your GOG copy and the FMOD Engine for Mac to a
# finished, self-contained app. Runs every stage in order; a stage already
# done by this version of the toolchain is skipped, so after a failure (or a
# cancel) running it again picks up where it stopped. The installer app
# (tools/dmg) runs this; it works the same from a terminal.
#
#   tools/install.sh --game DIR --fmod DMG [--work DIR] [--dest DIR] [--clean-after]
#   tools/install.sh --check [--work DIR]
#
#   --game DIR     the GOG offline installer folder, or an installed game folder
#   --fmod DMG     FMOD Engine 2.02.21 for Mac (.dmg or its folder), from fmod.com
#                  (either can be left out when the build folder still has it)
#   --work DIR     build folder (default ~/Library/Application Support/SyberiaNative-install)
#   --dest DIR     where the app goes (default /Applications, or ~/Applications
#                  when /Applications can't be written)
#   --clean-after  delete the build folder once the app is in place (about 15 GB;
#                  a later reinstall then starts from scratch)
#   --check        only check this Mac (chip, macOS, Xcode tools, Unity, disk)
#
# Lines for the installer app on stdout:
#   @@check <name> ok|fail <message>       (--check)
#   @@step <n> <total> <title>             a stage starts
#   @@done <app path>                      finished
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
info() { printf '==> %s\n' "$*"; }

GAME_SRC="" FMOD="" CHECK=0 CLEAN=0 DEST=""
WORK="$HOME/Library/Application Support/SyberiaNative-install"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --game) GAME_SRC="${2:?--game needs a folder}"; shift 2 ;;
    --fmod) FMOD="${2:?--fmod needs the FMOD .dmg}"; shift 2 ;;
    --work) WORK="${2:?--work needs a folder}"; shift 2 ;;
    --dest) DEST="${2:?--dest needs a folder}"; shift 2 ;;
    --clean-after) CLEAN=1; shift ;;
    --check) CHECK=1; shift ;;
    -h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

# The installer app starts this with the plain GUI PATH. Its own Python and
# innoextract come first (toolchain/.venv, toolchain/bin), then the system,
# then Homebrew (innoextract when run from a checkout).
export PATH="$REPO/.venv/bin:$REPO/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:$PATH"
PY="$REPO/.venv/bin/python"
mkdir -p "$WORK"
WORK="$(cd "$WORK" && pwd)"
# the stages find the work dir through .work.conf; a checkout's own one is
# put back at the end
CONF_SAVED=""
if [[ -f "$REPO/.work.conf" ]]; then CONF_SAVED="$(cat "$REPO/.work.conf")"; fi
restore_conf() {
  [[ -d "$REPO" ]] || return 0   # --clean-after deleted the toolchain copy
  if [[ -n "$CONF_SAVED" ]]; then printf '%s\n' "$CONF_SAVED" > "$REPO/.work.conf"
  else rm -f "$REPO/.work.conf"; fi
}
trap restore_conf EXIT
printf 'SYBERIA_WORK=%q\n' "$WORK" > "$REPO/.work.conf"

# --- stop the whole tree when the installer app cancels ----------------------
# (bash runs a trap only between commands, so every stage runs in the
# background and is waited for)
CHILD=""
kill_tree() { local p; for p in $(pgrep -P "$1" 2>/dev/null); do kill_tree "$p"; done; kill -TERM "$1" 2>/dev/null || true; }
on_term() { [[ -n "$CHILD" ]] && kill_tree "$CHILD"; echo "cancelled" >&2; exit 143; }
trap on_term TERM INT HUP
run() { "$@" & CHILD=$!; local rc=0; wait "$CHILD" || rc=$?; CHILD=""; return "$rc"; }

# --- checks ------------------------------------------------------------------
FAILED=0
check() {   # name ok|fail message
  if [[ $CHECK -eq 1 ]]; then echo "@@check $1 $2 $3"
  elif [[ "$2" == fail ]]; then echo "error: $3" >&2
  fi
  [[ "$2" == ok ]] || FAILED=1
}
check_mac() {
  if [[ "$(uname -m)" == arm64 ]]; then check chip ok "$(sysctl -n machdep.cpu.brand_string 2>/dev/null || echo "Apple Silicon")"
  else check chip fail "this Mac has an Intel processor; the game is built for Apple Silicon"; fi
  local v; v="$(sw_vers -productVersion)"
  if [[ "${v%%.*}" -ge 14 ]]; then check macos ok "macOS $v"
  else check macos fail "macOS $v; macOS 14 or later is needed"; fi
  if xcode-select -p >/dev/null 2>&1 && xcrun --find clang >/dev/null 2>&1 && [[ -d "$(xcrun --show-sdk-path 2>/dev/null)" ]]; then
    check xcode ok "Xcode command line tools: $(xcode-select -p)"
  else
    check xcode fail "the Xcode command line tools are missing (xcode-select --install)"
  fi
  if [[ -x "$PY" ]] && "$PY" -I -c "import iced_x86, UnityPy, lz4" 2>/dev/null; then
    check python ok "Python $("$PY" -I -c 'import platform; print(platform.python_version())')"
  else
    check python fail "Python with iced-x86, UnityPy and lz4 not found in $REPO/.venv"
  fi
  local out
  if out="$(bash "$REPO/tools/find_unity.sh" 2>&1)"; then
    check unity ok "$(source "$WORK/unity.env"; echo "${UNITY_APP%/Unity.app}")"
  else
    check unity fail "$(printf '%s\n' "$out" | grep -m1 -E 'error:|not found|no arm64' | sed 's/^.*error:[^ ]* *//')"
  fi
  # the extracted game (~19 GB), its converted shaders and the build (~15 GB);
  # the app's data are clones of the extracted files on the same volume
  local need=$((36 * 1024 * 1024)) free
  [[ -e "$WORK/game" ]] && need=$((16 * 1024 * 1024))
  free=$(df -k "$WORK" | awk 'NR==2{print $4}')
  if [[ $free -ge $need ]]; then check disk ok "$((free / 1024 / 1024)) GB free"
  else check disk fail "$((free / 1024 / 1024)) GB free; about $((need / 1024 / 1024)) GB are needed"; fi
}
if [[ $CHECK -eq 1 ]]; then
  check_mac
  exit $FAILED
fi

# --- the install ---------------------------------------------------------------
if [[ -n "$GAME_SRC" ]]; then
  [[ -d "$GAME_SRC" ]] || die "not a folder: $GAME_SRC"
  GAME_SRC="$(cd "$GAME_SRC" && pwd)"
else
  [[ -f "$WORK/game/SyberiaHD.exe" ]] || die "--game is required (the folder with your GOG copy)"
fi
if [[ -n "$FMOD" ]]; then [[ -e "$FMOD" ]] || die "not found: $FMOD"
else [[ -f "$WORK/plugins/libfmodstudio.dylib" ]] || die "--fmod is required (FMOD Engine 2.02.21 for Mac, from fmod.com)"; fi
if [[ -z "$DEST" ]]; then
  DEST=/Applications
  [[ -w "$DEST" ]] || DEST="$HOME/Applications"
fi
mkdir -p "$DEST"
[[ -w "$DEST" ]] || die "can't write to $DEST"

# A stage is done when its stamp holds this toolchain's version. The scripts
# themselves are incremental, so a new version mostly redoes cheap work.
VERSION="$(cat "$REPO/VERSION" 2>/dev/null || true)"
if [[ -z "$VERSION" ]]; then   # a checkout: the version is its files
  VERSION="dev-$(cd "$REPO" && find setup.sh recomp tools -type f -not -path '*/__pycache__/*' -not -name '*.pyc' -print0 \
    | sort -z | xargs -0 shasum | shasum | cut -c1-12)"
fi
STAMPS="$WORK/install"
mkdir -p "$STAMPS"
# another game copy: everything is redone
FORCE=()
if [[ -n "$GAME_SRC" ]]; then
  if [[ "$(cat "$STAMPS/source" 2>/dev/null)" != "$GAME_SRC" ]]; then
    rm -f "$STAMPS"/*.done
    FORCE=(--force)
  fi
  printf '%s\n' "$GAME_SRC" > "$STAMPS/source"
fi

TOTAL=9 N=0
stage() {   # stage <id> <title> <command...>: run unless done
  local id="$1" title="$2"; shift 2
  N=$((N + 1))
  echo "@@step $N $TOTAL $title"
  if [[ "$(cat "$STAMPS/$id.done" 2>/dev/null)" == "$VERSION" ]]; then
    info "already done"
    return 0
  fi
  local t0=$SECONDS
  "$@"
  info "$title: $((SECONDS - t0)) s"
  echo "$VERSION" > "$STAMPS/$id.done"
}

s_check() { check_mac; [[ $FAILED -eq 0 ]] || exit 1; }
s_game() { run bash "$REPO/setup.sh" "${GAME_SRC:-$WORK/game}" --work "$WORK" ${FORCE[@]+"${FORCE[@]}"}; }
s_fmod() {
  if [[ -n "$FMOD" ]]; then run bash "$REPO/tools/setup_fmod.sh" "$FMOD"
  else info "using the FMOD libraries in $WORK/plugins"; fi
}
s_runtime() {
  run bash "$REPO/tools/find_unity.sh"
  run bash "$REPO/tools/build_libil2cpp.sh"
  run "$PY" -I "$REPO/tools/check_layouts.py"
}
s_probe() { run bash "$REPO/tools/build_match_probe.sh"; }
s_bind() {
  run "$PY" -I "$REPO/recomp/bind_runtime.py"
  run "$PY" -I "$REPO/recomp/prototypes.py"
  run "$PY" -I "$REPO/recomp/bridge.py"
  run bash "$REPO/tools/build_bridge_native.sh"
}
map_of() {   # the runtime map's bindings, as one hash
  "$PY" -I -c 'import json, sys; m = json.load(open(sys.argv[1]))["map"]
print(json.dumps({k: v["symbol"] for k, v in m.items()}, sort_keys=True))' "$WORK/bind/runtime_map.json" | shasum
}
s_code() {
  run bash "$REPO/recomp/build_game.sh" --retranslate -O2
  # The build dumps the internal calls' signatures and names the C runtime's
  # math functions; the runtime binding anchors on both, and on a first install
  # they didn't exist yet when it ran. Bind again, and build again when that
  # changes the map, until it settles.
  local round before
  for round in 1 2 3; do
    before="$(map_of)"
    s_bind
    [[ "$(map_of)" == "$before" ]] && return 0
    info "the runtime map changed with the build's dumps: building again"
    run bash "$REPO/recomp/build_game.sh" --retranslate -O2
  done
  die "the runtime map did not settle after 3 rounds"
}
s_shaders() { run bash "$REPO/tools/shaders/convert.sh"; }
s_app() { run bash "$REPO/tools/make_app.sh" --standalone --out "$DEST"; }

stage check   "Checking this Mac"                 s_check
stage fmod    "Adding FMOD for Mac"               s_fmod   # first: a wrong .dmg shows at once
stage game    "Extracting your game"              s_game
stage runtime "Building the IL2CPP runtime"       s_runtime
stage probe   "Building the runtime reference"    s_probe
stage bind    "Matching runtime functions"        s_bind
stage code    "Translating the game code to arm64" s_code
stage shaders "Converting the shaders to Metal"   s_shaders
rm -f "$STAMPS/app.done"   # always put the app in place again
stage app     "Putting the app together"          s_app

APP="$(cat "$WORK/app.path")"
# for the installer's clean-up list: Unity is needed only to build
echo "@@unity $(source "$WORK/unity.env"; echo "$UNITY_APP")"
if [[ $CLEAN -eq 1 ]]; then
  info "deleting the build folder $WORK"
  # the toolchain may live inside it (the installer app copies it there)
  case "$REPO/" in "$WORK/"*) cd /; esac
  rm -rf "$WORK"
fi
info "installed $APP"
echo "@@done $APP"
