# Syberia – Remastered for Mac: a native Apple Silicon port with Metal

Play your own GOG copy of *Syberia – Remastered* natively on Apple Silicon
Macs (M1, M2, M3, M4 and later), with Metal graphics, and without Wine,
CrossOver, Whisky, Parallels or Rosetta.

<a href="https://recomplauncher.com"><picture><source media="(prefers-color-scheme: dark)" srcset="https://recomplauncher.com/assets/press/launcher/badge-light.svg"><img alt="Get it on RecompLauncher" src="https://recomplauncher.com/assets/press/launcher/badge-dark.svg" height="48"></picture></a>

**How to play:** you need the Windows version of the game from GOG (its offline
installer, or an installed copy) and the free FMOD Engine for Mac. Give both to
[the app](#install) or to [RecompLauncher](#with-recomplauncher), wait 40 to 60
minutes while it builds the game on your Mac, and play.

This repository is a **toolchain, not the game**. It takes the Windows release
of the game (Unity 2022.3, IL2CPP, HDRP) and:

- recompiles the game's x86-64 code ahead of time to C, then builds it for
  arm64;
- runs it on Unity's own macOS arm64 player;
- translates every Direct3D 11 shader to Metal, tessellation included;
- swaps the Windows-only plugins for their Mac builds (FMOD) or for shims.

The result is a self-contained `SyberiaHD.app`, which **Syberia Native** builds
the first time you open it and starts from then on.

<p align="center">
  <img src="docs/screenshots/01.jpg" width="49%" alt="Syberia – Remastered running natively on an Apple Silicon Mac">
  <img src="docs/screenshots/02.jpg" width="49%" alt="Syberia – Remastered on macOS with Metal">
  <img src="docs/screenshots/03.jpg" width="49%" alt="Syberia – Remastered native arm64 macOS port">
  <img src="docs/screenshots/04.jpg" width="49%" alt="Syberia – Remastered on Apple Silicon">
</p>

> **No game files are included.** The repository and the app you download hold
> no game binaries, assets, shaders, metadata, or decompiled or translated game
> code. You give the app your own copy, and everything it extracts or
> builds stays on your Mac. A pre-commit hook (`tools/check_clean.sh`) refuses
> commits that contain anything that looks like game content. Unity and FMOD
> are also inputs you fetch yourself, under their own licenses.

## Status

The game is playable: graphics, sound, video and saves work, and it opens in
native macOS fullscreen.

Known issues:

- A few depth-of-field tiles can blur a small strip of the picture (for
  example where Kate meets the table in the first scene).
- GOG Galaxy features (achievements, cloud saves, overlay) are not available.
  Saves are kept locally.
- The app is signed ad hoc, not notarized.

[PORTING.md](PORTING.md) has the design, the numbers behind it, and the open
problems.

## Requirements

- A Mac with Apple Silicon (an M-series chip) and macOS 14 Sonoma or later.
- Xcode command line tools (`xcode-select --install`; the app offers to
  install them).
- About 40 GB of free disk space during setup. The finished game takes about
  19 GB; the rest is deleted when setup is done.
- Your copy of **Syberia – Remastered from GOG** (Windows): the folder with
  `setup_syberia_-_remastered_*.exe` and its `.bin` parts, or an installed
  game folder (one with `SyberiaHD.exe`).
- **Unity 2022.3.62f2** with Mac Build Support (IL2CPP). The app can
  download it from Unity's servers for you (about 5 GB; you accept the Unity
  Terms of Service).
- **FMOD Engine 2.02.21 for Mac** (the `.dmg`). Sign in at
  [fmod.com/download](https://www.fmod.com/download), accept FMOD's license,
  and download it. It is free, but not ours to redistribute.

## Install

### With the app (recommended)

1. Download **`syberia-remastered-native-<version>-macos-arm64.zip`** from the
   [latest release](https://github.com/VictorMarcinschi/syberia-remastered-native-macos/releases/latest)
   and double-click it to unpack it.
2. Put **Syberia Native** where you keep your apps and open it. It is not
   notarized, so the first time macOS asks you to allow it: open System
   Settings > Privacy & Security and click **Open Anyway**.
3. The first time, it sets the game up:
   1. It checks your Mac.
   2. You choose your GOG folder and the FMOD `.dmg`.
   3. It builds the game, which takes 40 to 60 minutes.

   If it stops, opening the app again continues from the step that failed.
4. Click **Play**. From now on, opening **Syberia Native** starts the game.

The game is kept in `~/Library/Application Support/Syberia Native`. To remove it,
delete the app and that folder. Your saves are in
`~/Library/Application Support/local.syberia-native.SyberiaHD`.

**Coming from version 0.2 or earlier?** Those versions put `SyberiaHD.app` in
`/Applications`, and it keeps working. The new app builds its own copy and uses
the same saves; when it's done, it offers to move the old one to the Trash.

### With RecompLauncher

[RecompLauncher](https://recomplauncher.com) installs the same
zip, asks for the same two files on its own setup screen, and builds the game
without the app's window. The Xcode command line tools have to be installed
first (`xcode-select --install`).

Everything stays in the game's folder in the launcher's library: the built
game, saves, settings, logs, and what a later release needs to build again
without your GOG copy. Unity is downloaded only if this Mac doesn't have it,
once you accept its terms, and is removed after the build. The game's graphics,
sound and subtitle settings can also be changed on its page in the launcher.
Saves from a game set up outside the launcher are not moved over.

### From a checkout

You can also install without the download. You need Homebrew's
`innoextract` and a Python environment:

```bash
git clone https://github.com/VictorMarcinschi/syberia-remastered-native-macos.git
cd syberia-remastered-native-macos
brew install innoextract
python3 -m venv .venv && .venv/bin/pip install iced-x86 UnityPy lz4
tools/install.sh --check
tools/install.sh --game "/path/to/Syberia Remastered" --fmod ~/Downloads/fmodstudioapi20221mac-installer.dmg
```

This puts `SyberiaHD.app` in `/Applications`. If an install fails or is cancelled, running it again continues from the
step it stopped at. `tools/install.sh --help` lists the options. To build the
release's zip yourself, run `bash tools/dmg/make_release.sh <version>` in the
same checkout; it writes it to `dist/`.

## Legal

This is an unofficial fan project. It is not affiliated with, endorsed by or
supported by Microids, Virtuallyz Gaming, GOG, Unity Technologies or Firelight
Technologies. *Syberia* is a trademark of its owners; the screenshots show
their game, running through this port. You need a legally obtained copy of
the game. The code in this repository is under the [MIT License](LICENSE);
the game, Unity and FMOD stay under their own licenses.

## How the app works

`tools/dmg/make_release.sh` builds the release's zip (about 20 MB). It holds
Syberia Native, which is this repository's scripts, a relocatable Python with
the toolchain's packages and `innoextract` with its libraries; no game, Unity
or FMOD files (it refuses to build if any turn up). When the app is opened
(`tools/dmg/Installer.swift`) and the game is built, it starts the game and
ends. Otherwise its window:

1. checks the Mac (Apple Silicon, macOS 14, Xcode command line tools, Unity,
   disk space). It offers to install the command line tools, and to download
   Unity 2022.3.62f2 with Mac Build Support (IL2CPP) from Unity's servers
   (`tools/get_unity.sh`: checks Unity's package signatures and unpacks them,
   no administrator rights);
2. asks for your GOG folder and the FMOD Engine for Mac `.dmg`;
3. runs `tools/recomplauncher.py --prepare`, which runs `tools/install.sh`
   (40 to 60 minutes), with progress and the log. Everything goes into
   `~/Library/Application Support/Syberia Native`: the game, and in `build/` the
   files a later version needs to update it without your GOG copy (clones, so
   they take almost no extra space). A Unity it downloaded and the other build
   files are deleted;
4. lists what is no longer needed, with paths and sizes: the FMOD installer, a
   Unity that was already on this Mac, and a game installed by version 0.2 or
   earlier. Nothing is ticked; what you tick goes to the Trash after a
   confirmation that names it again.

A new version that builds the game the same way just starts it. When the build
scripts have changed, the window offers to update the game, or to play without
updating.

`SYBERIA_INSTALLER_PREVIEW=installing` (or `done`) shows that page of the
window with made-up progress, for working on it; nothing is run or removed.
`=run` starts the setup at once with the files in `SYBERIA_GAME` and
`SYBERIA_FMOD`.

The same app has two modes without a window, which `recomplauncher.json`
describes for RecompLauncher (`tools/recomplauncher.py`):

- `--prepare --game=PATH --fmod=PATH --data DIR` builds the game in `DIR` and
  prints `progress <0-1> <text>` lines; `--download-unity --accept-unity-terms`
  lets it download Unity when it's missing. When the game is already built by
  the same scripts from the same copy, it does nothing.
- `--play --data DIR` starts the game built there, with its saves, settings,
  window preferences and logs in `DIR` too.

A failed or cancelled setup continues from the step it stopped at. The
app is signed ad hoc, not notarized: macOS asks you to allow it in
System Settings > Privacy & Security the first time.

`tools/install.sh` runs the same build from a checkout:

```bash
tools/install.sh --game "/path/to/Syberia Remastered" --fmod ~/Downloads/fmodstudioapi20221mac-installer.dmg
```

It uses its own work directory (`--work`, default
`~/Library/Application Support/SyberiaNative-install`) and puts the
checkout's `.work.conf` back when it ends. `make_app.sh --standalone` is what
makes the app self-contained: the data, the DLL and FMOD are copied in (APFS
clones, so no extra space on the same volume) instead of linked to the work
directory.

## Building stage by stage

```bash
./setup.sh "/path/to/Syberia Remastered"
```

Options:

- `--work DIR`: put the work directory somewhere else (it must be outside the repo)
- `--isa`: also count the x86-64 instructions in the game code (takes a few seconds)
- `--force`: extract again

Setup tests the installer's checksums, extracts the game to `<work>/game`
(skipping GOG redistributables and installer-only files), checks the expected
files, and writes `<work>/analysis/report.md`. The `patch_*.exe` files are not
needed when the `setup_*.exe` is current.

For stage 3, install Unity 2022.3.62f2 with the **Mac Build Support (IL2CPP)**
module (Unity Hub link: `unityhub://2022.3.62f2/7670c08855a9`), then run:

```bash
./tools/find_unity.sh
./tools/build_libil2cpp.sh
python3 -I tools/check_layouts.py
```

The first finds and checks Unity and writes `<work>/unity.env`. The second
builds the IL2CPP runtime for arm64 with Unity's own toolchain (about 30 s).
The third confirms the runtime's structs have the same layout on Windows x64
and macOS arm64.

For stage 4 (needs the Python environment), run:

```bash
python3 -m venv .venv && .venv/bin/pip install iced-x86
recomp/tests/run.sh -O2          # differential tests on our own code (instructions, C++ exceptions, ABI bridge, P/Invoke shims)
recomp/build_game.sh             # translate GameAssembly.dll and build it for arm64
```

To name the runtime functions the game calls (runtime binding):

```bash
tools/build_match_probe.sh               # IL2CPP of the assemblies shared with Unity, arm64 (about 2 min)
.venv/bin/python -I recomp/bind_runtime.py   # match Windows runtime functions to native ones (about 80 s)
.venv/bin/python -I recomp/prototypes.py     # C prototypes and ABI classes from DWARF (about 3 min)
```

They write `<work>/il2cpp-match` (about 1 GB with debug info) and
`<work>/bind/runtime_map.json` and `prototypes.json`.

To call the native runtime from translated code (ABI bridge), run these before
`build_game.sh --retranslate`:

```bash
.venv/bin/python -I recomp/bridge.py     # thunk signatures, code registration (about 10 s)
tools/build_bridge_native.sh             # native runtime archive + wrappers into <work>/native
```

`build_game.sh` writes everything to `<work>/recomp`: the generated C, the
objects, and `libgame_recomp.dylib`. It takes about 95 s to translate and
7 min to compile on 10 cores; a retranslation recompiles only the files that
changed. With the bridge, it also builds the boot probe (`boot_game`), which
starts the native IL2CPP runtime on the game's metadata. The probe writes
every internal call's signature (`<work>/bind/icalls.jsonl`), from which
`build_game.sh` generates the icall thunks and binds the runtime's own
internal calls. It also runs the C runtime's unnamed math functions on test
inputs next to native libm to name them (`recomp/crt_bind.py`), and translates
again if either step changed the bindings. After `bind_runtime.py`, run
`prototypes.py` and `bridge.py` again before building.

For stage 5, give the game's shaders Metal programs (needs the Python
environment with `UnityPy` and `lz4`):

```bash
.venv/bin/pip install UnityPy lz4
tools/shaders/convert.sh --validate      # all data files; the first run takes a while
```

It fetches and builds Unity's open-source HLSLcc (with our patches from
`tools/shaders/hlslcc-patches`) into `<work>/tools/hlslcc`. Then it
translates every D3D11 shader and compute program of your copy to Metal, and
writes the data files that changed to `<work>/shaders/<Game>_Data`. Your copy
is never written. HLSLcc results are cached there, so a rerun only translates
what changed. `--validate` compiles every distinct Metal program with the
Metal framework, as the player does at load time. It also lists Metal as the
game's graphics API in its copy of `globalgamemanagers` (the game was built
for Direct3D), so the player picks the Metal device by itself.

The game plays its sound and paces its intro with FMOD Studio, which it ships
only as a Windows DLL. FMOD publishes a Mac build of the same version, but it
is not ours to redistribute, so it is an input like the game copy: sign in at
[fmod.com](https://www.fmod.com/download), accept FMOD's license, download
**FMOD Engine 2.02.21 for Mac**, and give setup the `.dmg`:

```bash
tools/setup_fmod.sh ~/Downloads/fmodstudioapi20221mac-installer.dmg
```

It checks the version, copies `libfmod.dylib` and `libfmodstudio.dylib`
(arm64) to `<work>/plugins`, and `make_app.sh` links them into the app. The
game's FMOD calls then go to them through typed thunks generated from the
game's metadata (`recomp/pinvokes.py`). Without it the game runs silent and
stops on a black screen after the intro.

To put the app together and start it (Unity's Mac player, the game library,
your data linked in, the converted shader files in place of their
originals, the icon from your copy's `.exe`, and FMOD if you provided it):

```bash
tools/make_app.sh
open "$(cat "<work>/app.path")"
```

The game opens in native macOS fullscreen (its own Space, as with the green
window button; the game's default display mode, which Unity's Mac player maps
to AppKit fullscreen), at the display's size in points (1728x1080 on a 16"
MacBook Pro) until you choose another resolution in the game's Settings >
Display; the list goes up to the panel's native pixels. To see the log, start the
executable instead: `"$(cat "<work>/app.path")/Contents/MacOS/<Game>" -logFile -`.
Started from Finder, Unity writes `~/Library/Logs/<company>/<product>/Player.log`,
which also gets the recompiler's own messages (stderr), fatal errors
included. `RC_ABORT=1` turns a fatal error into a crash, so macOS writes a
crash report with the native stack.
Unity remembers the last display mode and resolution, including those given
on the command line (sizes are in pixels, so a window is half as large on a
Retina display): after a windowed run (`-screen-fullscreen 0
-screen-width 1280 -screen-height 720`), start once with
`-screen-fullscreen 1` (or press the green button) to go back to fullscreen.

The app goes to `<work>/app`; `--out DIR` picks another folder. The script only
ever replaces an app it built itself.

How far it gets is in [PORTING.md](PORTING.md). `RC_VERBOSE=1` prints what the recompiler does, and
`RC_ABORT=1` turns its fatal errors into crashes with a native stack in the
crash report (translated functions are named `F_<address>`).
`RC_TRACE_ICALLS=Shader::PropertyToID,SetComputeVectorParam` logs every call of
the internal calls (game code calling into Unity) whose name contains one of
the parts, with their arguments and results; start a part with `!` for a
static method.

To check that the repo is clean at any time:

```bash
./tools/check_clean.sh
```
