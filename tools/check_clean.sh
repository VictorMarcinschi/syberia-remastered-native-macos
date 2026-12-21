#!/usr/bin/env bash
# Fails if anything that looks like game content (or a third-party plugin such
# as FMOD, which you provide at setup) is in the repo (tracked,
# staged or untracked-but-not-ignored). Run by the pre-commit hook.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
bad=0
while IFS= read -r -d '' f; do
  [[ -f "$f" ]] || continue
  name="$(basename "$f")"
  if [[ "$name" =~ \.(exe|bin|dll|dat|assets|resS|resource|bank|bundle|dylib|dmg)$ ]] \
     || [[ "$name" =~ ^(globalgamemanagers|level[0-9]+|SyberiaHD) ]]; then
    echo "game-like file in repo: $f"; bad=1
  fi
  size=$(stat -f %z "$f")
  if (( size > 2*1024*1024 )); then
    echo "file over 2 MB in repo (game data?): $f"; bad=1
  fi
  # Unity/IL2CPP magic numbers: serialized-file header, metadata, PE images
  head4=$(xxd -p -l 4 "$f" 2>/dev/null || true)
  case "$head4" in
    af1bb1fa) echo "IL2CPP metadata in repo: $f"; bad=1;;
    4d5a*)    echo "Windows PE binary in repo: $f"; bad=1;;
    cffaedfe|cafebabe) echo "Mach-O binary in repo (a plugin such as FMOD?): $f"; bad=1;;
  esac
done < <(git ls-files -z --cached --others --exclude-standard)
if (( bad )); then echo "refusing: keep game files in the work dir, outside the repo"; exit 1; fi
echo "clean: no game files in the repository"
