# syberia-native

A toolchain for porting **your own copy** of *Syberia – Remastered* (GOG,
Windows) so it runs natively on Apple Silicon Macs, with Metal graphics.

This repository holds **no game files or game-derived material**: no binaries,
assets, shaders, metadata, and no decompiled or translated game code. You give
it your copy at setup time. Everything it extracts or produces goes into a work
directory outside the repo (default `~/Library/Application Support/SyberiaNative`).
A pre-commit hook (`tools/check_clean.sh`) refuses commits that contain anything
that looks like game content.

## Status

| Stage | What it does | State |
|---|---|---|
| 1. Input | Checks and extracts the GOG offline installer, or links to an installed game | **working** |
| 2. Analysis | Reads the binaries: Unity version, IL2CPP metadata, function map, Win32 imports, plugins, x86-64 instruction census | **working** |
| 3. Engine | Uses Unity 2022.3.62f2's own macOS arm64 Metal player, from your own Unity install; builds the IL2CPP runtime natively; checks struct layouts | **working** |
| 4. Code | Translates the game's IL2CPP x86-64 code to arm64 ahead of time | in progress: translator works and the game builds; the ABI bridge, engine icalls and C++ exceptions work; the Mac player loads the game library and runs the game's managed start-up until it reaches runtime functions that aren't bound yet |
| 5. Shaders | Translates D3D11 shader bytecode to Metal | planned |
| 6. Assets and plugins | Retargets serialized data; replaces or stubs Windows-only plugins | planned |
| 7. App | Builds the app in the work directory | started: `tools/make_app.sh` puts it together from the Mac player, the game library and your data |

The game cannot be played natively yet. See [PORTING.md](PORTING.md) for the
design, the numbers it is based on, and the open problems.

## Requirements

- Apple Silicon Mac, macOS 14 or later, Xcode (for `llvm-objdump` and clang)
- Homebrew (setup installs `innoextract` if it's missing)
- About 16 GB of free disk space for the extracted game
- Your GOG copy: the folder containing `setup_syberia_-_remastered_*.exe` and
  its `.bin` parts, or an already-installed game folder (one with `SyberiaHD.exe`)

## Installer

`tools/dmg/make_dmg.sh` builds `dist/Syberia-Native-Installer.dmg` (about
30 MB). It holds a wizard app, this repository's scripts, a relocatable Python
with the toolchain's packages and `innoextract` with its libraries; no game,
Unity or FMOD files (it refuses to build if any turn up). The wizard:

1. checks the Mac (Apple Silicon, macOS 14, Xcode command line tools, Unity,
   disk space). It offers to install the command line tools, and to download
   Unity 2022.3.62f2 with Mac Build Support (IL2CPP) from Unity's servers
   (`tools/get_unity.sh`: checks Unity's package signatures and unpacks them
   into `~/Applications/Unity/Hub/Editor`, no administrator rights);
2. asks for your GOG folder and the FMOD Engine for Mac `.dmg`;
3. copies its toolchain to `~/Library/Application Support/SyberiaNative-install`
   and runs `tools/install.sh` there (about 40 minutes), with progress and the
   log;
4. installs a self-contained `SyberiaHD.app` in `/Applications` (or
   `~/Applications` if `/Applications` can't be written) and, if you leave the
   box ticked, deletes the build folder;
5. lists what the game no longer needs, with paths and sizes: the build
   folder (if kept), Unity (ticked only when the installer downloaded it) and
   the FMOD installer. The ticked items go to the Trash after a confirmation
   that names them again.

`SYBERIA_INSTALLER_PREVIEW=installing` (or `done`) shows that page of the
wizard with made-up progress, for working on it; nothing is run or removed.

A failed or cancelled install continues from the step it stopped at. The
installer is signed ad hoc, not notarized: macOS asks you to allow it in
System Settings > Privacy & Security the first time.

`tools/install.sh` runs the same install from a checkout:

```bash
tools/install.sh --game "/path/to/Syberia Remastered" --fmod ~/Downloads/fmodstudioapi20221mac-installer.dmg
```

It uses its own work directory (`--work`, default
`~/Library/Application Support/SyberiaNative-install`) and puts the
checkout's `.work.conf` back when it ends. `make_app.sh --standalone` is what
makes the app self-contained: the data, the DLL and FMOD are copied in (APFS
clones, so no extra space on the same volume) instead of linked to the work
directory.

## Usage, step by step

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

For stage 4 (needs `brew install lld` and the Python environment), run:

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
originals, and FMOD if you provided it):

```bash
tools/make_app.sh
open "$(cat "<work>/app.path")"
```

The game opens in native macOS fullscreen (its own Space, as with the green
window button; the game's default display mode, which Unity's Mac player maps
to AppKit fullscreen), at the display's resolution. To see the log, start the
executable instead: `"$(cat "<work>/app.path")/Contents/MacOS/<Game>" -logFile -`.
Started from Finder, Unity writes `~/Library/Logs/<company>/<product>/Player.log`,
which also gets the recompiler's own messages (stderr), fatal errors
included. `RC_ABORT=1` turns a fatal error into a crash, so macOS writes a
crash report with the native stack.
Unity remembers the last display mode and resolution, including those given
on the command line: after a windowed run (`-screen-fullscreen 0
-screen-width 1280 -screen-height 720`), start once with
`-screen-fullscreen 1` (or press the green button) to go back to fullscreen.

The app goes to `<work>/app`, or to `~/Applications` when the work
directory's path has a space (the default one does). Unity's Mac player
doesn't escape the path when it hands the game's videos to AVFoundation, so
from a path with a space no video plays. `--out DIR` picks another folder
(without spaces); the script only ever replaces an app it built itself.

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
