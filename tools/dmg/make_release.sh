#!/usr/bin/env bash
# Build what a release holds:
#
#   dist/syberia-remastered-native-<version>-macos-arm64.zip
#
# It is the only file: launchers want one per system, and recomplauncher.com
# picks a disk image over the zip and can't read recomplauncher.json from it.
#
#   Syberia Native.app             tools/dmg/Installer.swift: builds the game the
#                                  first time it is opened, starts it after that;
#                                  with --prepare or --play, tools/recomplauncher.py
#     Contents/Resources/toolchain   this repository's files (exactly the ones
#                                    tools/check_clean.sh passes), plus
#       python/                      a relocatable Python with the venv's packages
#       bin/innoextract, lib/        to unpack GOG installers, with its libraries
#       VERSION                      what tools/install.sh's stage stamps compare
#       GAME_VERSION                 what tells the app a built game is up to date
#   recomplauncher.json            how a launcher sets the game up and starts it
#   Read Me.txt, Third-Party Notices.txt
#
# No game files, nothing derived from them, and no Unity or FMOD files go in:
# the app asks for your GOG copy and FMOD, and fetches Unity from Unity.
#
#   tools/dmg/make_release.sh [version]   (default: the last tag's; needs the .venv
#                                         and Homebrew's innoextract)
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }

PY="$REPO/.venv/bin/python"
[[ -x "$PY" ]] || die "python env missing: python3 -m venv .venv && .venv/bin/pip install iced-x86 UnityPy lz4"
INNO="$(command -v innoextract || true)"
[[ -n "$INNO" ]] || die "innoextract missing: brew install innoextract"
RELEASE="${1:-$(git -C "$REPO" describe --tags --abbrev=0)}"
RELEASE="${RELEASE#v}"
[[ "$RELEASE" =~ ^[0-9]+(\.[0-9]+)*$ ]] || die "not a version: $RELEASE"
NAME="Syberia Native"
OUT="$REPO/dist"
STAGE="$OUT/stage"
APP="$STAGE/$NAME.app"
C="$APP/Contents"
TC="$C/Resources/toolchain"

info "checking the repository holds no game files"
bash "$REPO/tools/check_clean.sh"

rm -rf "$STAGE"
mkdir -p "$C/MacOS" "$TC"

info "compiling the app"
swiftc -O -swift-version 5 -parse-as-library -target arm64-apple-macos14.0 \
  "$REPO/tools/dmg/Installer.swift" -o "$C/MacOS/$NAME"   # launchers take a program named Installer for a setup
cat > "$C/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleExecutable</key><string>$NAME</string>
  <key>CFBundleIdentifier</key><string>local.syberia-native.launcher</string>
  <key>CFBundleName</key><string>$NAME</string>
  <key>CFBundleDisplayName</key><string>$NAME</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$RELEASE</string>
  <key>CFBundleVersion</key><string>$RELEASE</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSArchitecturePriority</key><array><string>arm64</string></array>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
</dict></plist>
EOF
plutil -lint "$C/Info.plist" > /dev/null

info "copying the toolchain (the repository's files)"
# docs/ (README screenshots) is for the repository page, not the toolchain.
(cd "$REPO" && git ls-files -z --cached --others --exclude-standard \
   | perl -0 -ne 'print unless m{^(docs/|recomplauncher\.json\0?$)}' | rsync -a --from0 --files-from=- ./ "$TC/")
rm -f "$TC/.work.conf"

info "bundling Python and innoextract"
"$PY" -I "$REPO/tools/dmg/bundle.py" python "$PY" "$TC/python"
mkdir -p "$TC/.venv/bin"
ln -s ../../python/bin/python3 "$TC/.venv/bin/python"
ln -s ../../python/bin/python3 "$TC/.venv/bin/python3"
"$PY" -I "$REPO/tools/dmg/bundle.py" binary "$INNO" "$TC/bin" "$TC/lib"

# belt and braces: nothing from the game, Unity or FMOD in the package
bad="$(find "$STAGE" \( -iname '*fmod*.dylib' -o -iname '*.dll' -o -iname '*.exe' -o -iname '*.assets' \
          -o -iname 'globalgamemanagers*' -o -iname 'UnityPlayer*' -o -iname 'global-metadata.dat' \) -print)"
[[ -z "$bad" ]] || die "files that must not ship are in the package:"$'\n'"$bad"

"$TC/python/bin/python3" -I -B "$TC/tools/recomplauncher.py" --version > "$TC/GAME_VERSION"
(cd "$TC" && find . -type f -not -path './python/*' -print0 | sort -z | xargs -0 shasum | shasum | cut -c1-16) > "$TC/VERSION"
info "toolchain version $(cat "$TC/VERSION")"

info "collecting licences"
N="$STAGE/Third-Party Notices.txt"
{
  echo "Syberia Native bundles these open-source components."
  echo "Syberia – Remastered, Unity and FMOD are not included."
  section() { printf '\n\n==== %s ====\n\n' "$1"; }
  section "Python $("$TC/python/bin/python3" -I -c 'import platform; print(platform.python_version())')"
  cat "$TC/python/lib/python3."*/LICENSE.txt
  for d in "$TC"/python/lib/python3.*/site-packages/*.dist-info; do
    section "$(basename "$d" .dist-info)"
    grep -m1 -E '^(License|License-Expression):' "$d/METADATA" || true
    find "$d" -type f \( -iname 'LICEN[CS]E*' -o -iname 'COPYING*' -o -path '*/licenses/*' \) -print0 \
      | xargs -0 cat 2>/dev/null || true
  done
  for f in innoextract boost xz zstd mpdecimal; do
    p="$(brew --prefix "$f" 2>/dev/null || echo "/opt/homebrew/opt/$f")"
    section "$f $(basename "$(readlink "$p" 2>/dev/null || echo "")")"
    found=""
    for l in "$p"/LICENSE* "$p"/COPYING "$p"/COPYING.0BSD; do [[ -f "$l" ]] && { cat "$l"; found=1; }; done
    [[ -n "$found" ]] || case "$f" in
      boost) echo "Boost Software License 1.0: https://www.boost.org/LICENSE_1_0.txt" ;;
      mpdecimal) echo "BSD 2-Clause License: https://www.bytereef.org/mpdecimal/" ;;
    esac
  done
} > "$N"
cp "$N" "$C/Resources/"

# after the last file goes in: anything added later breaks the seal, and macOS
# calls a downloaded app with a broken seal damaged and won't open it
info "signing (ad hoc)"
codesign -f -s - "$APP"
codesign --verify --deep --strict "$APP"

cat > "$STAGE/Read Me.txt" <<'EOF'
Syberia Native
==============

Syberia – Remastered as a native Apple Silicon (arm64, Metal) game, built on
your Mac from your own GOG copy. The first time you open the app it sets the
game up; after that, opening it starts the game. It contains no game files.

You need
  - an Apple Silicon Mac with macOS 14 or later, and about 40 GB free
  - the Xcode command line tools (the app offers to install them)
  - your GOG copy: the offline installer folder (setup_syberia_-_remastered_….exe
    and its .bin files), or an installed game folder
  - FMOD Engine 2.02.21 for Mac (fmodstudioapi20221mac-installer.dmg): free
    from https://www.fmod.com/download (sign in, FMOD Engine, older versions)
  - Unity 2022.3.62f2 with Mac Build Support (IL2CPP): the app can download
    it from Unity (about 5 GB), or use one you installed with Unity Hub

Opening it
  Keep the app wherever you like, for example in Applications. It is not notarized by Apple. Double-click it; when macOS says it can't
  check it, open System Settings > Privacy & Security and click "Open Anyway".

Setting up takes 40 to 60 minutes, once. If it stops, opening the app again
continues from the step that failed.

The built game is in ~/Library/Application Support/Syberia Native. To remove
everything, delete the app and that folder.
EOF

info "making the zip"
cp "$REPO/recomplauncher.json" "$STAGE/"
ZIP="$OUT/syberia-remastered-native-$RELEASE-macos-arm64.zip"
rm -f "$OUT"/syberia-remastered-native-*.zip
(cd "$STAGE" && zip -qry -X "$ZIP" .)   # -y keeps the links inside the app
UNZ="$(mktemp -d)"
unzip -q "$ZIP" -d "$UNZ"
sealed=1; codesign --verify --deep --strict "$UNZ/$NAME.app" || sealed=""
[[ "$(cd "$UNZ" && find . -name recomplauncher.json)" == ./recomplauncher.json ]] || sealed=""
cmp -s "$REPO/recomplauncher.json" "$UNZ/recomplauncher.json" || sealed=""
rm -rf "$UNZ"
[[ -n "$sealed" ]] || { rm -f "$ZIP"; die "the app does not come out of the zip as it went in"; }
info "built $ZIP ($(du -h "$ZIP" | cut -f1))"
