#!/usr/bin/env python3
"""Set the game up and start it: what the app's setup window runs, and what
RecompLauncher (or any launcher that reads recomplauncher.json) runs without one.

    recomplauncher.py --prepare [--game=PATH] [--fmod=PATH] [--data DIR]
                      [--download-unity --accept-unity-terms]
    recomplauncher.py --play [--data DIR] [game arguments...]
    recomplauncher.py --version     what decides whether a built game is up to date

The app runs this (tools/dmg/Installer.swift). Everything is written under DIR
(default $RECOMPLAUNCHER_DATA):

    SyberiaHD.app   the built game
    build/          what a later build needs: the game's files and FMOD
    cache/unity/    Unity, while it is needed (only when this downloaded it)
    home/           the game's home folder: saves and settings
    preferences/    window size and mode
    logs/           the last few Player logs

--prepare runs tools/install.sh and prints "progress <0-1> <text>" lines. It
does nothing when the game is already built by the same build scripts from the
same copy. Without --game and --fmod it builds from what the last run kept.
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
UNITY = "2022.3.62f2"
GAME = "SyberiaHD"
SETUP = re.compile(r"setup_syberia_-_remastered_.*\.exe$", re.I)
KEEP = {"game", "plugins", "copy"}   # of build/, once the game is built
LOGS = 5
# the stages of tools/install.sh, with rough minutes
STAGES = [0.1, 0.1, 6, 1, 2, 4, 25, 13, 1]
UNITY_MINUTES = 10
TICK = 5   # seconds


class Stop(Exception):
    """The setup can't go on; `wrong` is the input that has to be picked again."""
    def __init__(self, reason, wrong=None):
        super().__init__(reason)
        self.wrong = wrong


def remove(path: Path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


# --- progress ------------------------------------------------------------------

class Progress:
    """The bar. The long parts say nothing for many minutes, so it also moves with
    time: towards 95% of the part, slower and slower when the part takes longer."""
    def __init__(self):
        self.total, self.done, self.now, self.minutes, self.text, self.last = sum(STAGES), 0.0, 0.0, 0.0, "", None
        self.started, self.lock, self.stopped = time.monotonic(), threading.RLock(), threading.Event()
        self.thread = threading.Thread(target=self.tick, daemon=True)
        self.thread.start()

    def tick(self):
        while not self.stopped.wait(TICK):
            with self.lock:
                if self.minutes:
                    self.at(0.95 * (1 - math.exp(-1.5 * (time.monotonic() - self.started) / 60 / self.minutes)))

    def stop(self):
        self.stopped.set()
        self.thread.join()

    def part(self, minutes, text):
        """Start a part that takes about `minutes`."""
        with self.lock:
            self.done += self.minutes
            self.now, self.minutes, self.text, self.started = 0.0, minutes, text, time.monotonic()
            self.at(0)

    def at(self, fraction):
        with self.lock:
            self.now = max(self.now, self.minutes * min(fraction, 1))
            line = f"progress {min((self.done + self.now) / self.total, 0.99):.3f} {self.text}"
            if line != self.last:
                print(line, flush=True)
                self.last = line


child = None   # the script that is running


class Cancelled(Exception):
    pass


def on_term(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Cancelled


def run(cmd, env=None, on_line=lambda s: False):
    """Run a script and pass on what it prints. Returns (exit code, its error lines)."""
    global child
    child = p = subprocess.Popen([str(c) for c in cmd], env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    errors, buf = [], b""
    while chunk := p.stdout.read1(65536):
        # a carriage return ends a line too (innoextract redraws its progress bar)
        *lines, buf = re.split(rb"[\r\n]", buf + chunk)
        for raw in lines:
            line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw.decode("utf-8", "replace")).rstrip()
            if not line or on_line(line):
                continue
            if line.startswith("error:"):
                errors.append(line[6:].strip())
            print(line, flush=True)
    return p.wait(), errors


# --- the player's files --------------------------------------------------------

def game_source(path: Path):
    """(folder for setup.sh, what tells this copy from another) of the picked copy."""
    if path.is_file():
        if path.name.lower().startswith("patch_"):
            raise Stop("That is a GOG patch, not the game. Choose setup_syberia_-_remastered_….exe.", "game")
        if not SETUP.match(path.name):
            raise Stop("That is not the GOG installer of Syberia – Remastered. "
                       "Choose setup_syberia_-_remastered_….exe, with its .bin files beside it.", "game")
        return path.parent, f"installer {path.name} {path.stat().st_size}"
    if (path / f"{GAME}.exe").is_file() and (path / f"{GAME}_Data").is_dir():
        code = path / "GameAssembly.dll"
        if not code.is_file():
            raise Stop("GameAssembly.dll is missing from that folder. Choose a complete install of the game.", "game")
        return path, "installed " + hashlib.sha1(code.read_bytes()).hexdigest()
    found = sorted(f for f in path.iterdir() if SETUP.match(f.name)) if path.is_dir() else []
    if len(found) == 1:
        return game_source(found[0])
    raise Stop("No copy of Syberia – Remastered there. Choose the GOG installer "
               "(setup_syberia_-_remastered_….exe) or the installed game's folder.", "game")


def build_version() -> str:
    """Changes when what the build makes can change, not with every release."""
    h = hashlib.sha1()
    skip = {"recomplauncher.py", "check_clean.sh", "get_unity.sh", "test_shaders.py"}
    for top in ("setup.sh", "recomp", "tools"):
        root = REPO / top
        for f in sorted([root] if root.is_file() else root.rglob("*")):
            rel = f.relative_to(REPO)
            if not f.is_file() or f.name in skip or "dmg" in rel.parts or "__pycache__" in rel.parts:
                continue
            h.update(f"{rel}\0".encode() + f.read_bytes())
    return h.hexdigest()[:16]


# --- setup ---------------------------------------------------------------------

def prepare(args, data: Path, progress):
    build, app = data / "build", data / f"{GAME}.app"
    built, copy = build / "built", build / "copy"
    version = build_version()
    source, copy_id = game_source(Path(args.game)) if args.game else (None, None)
    fmod = Path(args.fmod) if args.fmod and Path(args.fmod).exists() else None
    kept_id = copy.read_text() if copy.is_file() else None

    if built.is_file() and built.read_text() == version and (app / "Contents/MacOS" / GAME).is_file() \
            and copy_id in (None, kept_id):
        print("progress 1 Already built")
        return
    if source is None and not (build / "game" / f"{GAME}.exe").is_file():
        raise Stop("The game's files kept from the last setup are gone. Choose your copy of the game again.", "game")
    if fmod is None and not (build / "plugins/libfmodstudio.dylib").is_file():
        raise Stop("Choose the FMOD Engine 2.02.21 for Mac (.dmg) again.", "fmod")

    build.mkdir(parents=True, exist_ok=True)
    # don't let the Mac sleep during the build
    subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])

    if copy_id and copy_id != kept_id:   # another copy: nothing of the last one is used
        remove(built)
        for name in ("game", "staging", "install", "copy"):
            remove(build / name)
        copy.write_text(copy_id)
    elif copy_id is not None and (build / "game" / f"{GAME}.exe").is_file():
        source = None   # the same copy, already unpacked

    # The scripts write beside themselves, and nothing may be written in the app:
    # they run from a copy (a checkout is used in place, and so is the copy the
    # app's window already made).
    tools = REPO
    if (REPO / "VERSION").is_file() and REPO != (build / "toolchain").resolve():
        tools = build / "toolchain"
        remove(tools)
        subprocess.run(["/usr/bin/ditto", "--noqtn", REPO, tools], check=True)

    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    unity_dir = data / "cache/unity" / UNITY
    if (unity_dir / "Unity.app").is_dir():
        env["UNITY_EDITOR"] = str(unity_dir / "Unity.app")

    def check():
        failed = {}
        def line(s):
            if m := re.match(r"@@check (\S+) (ok|fail) ?(.*)", s):
                print(f"{m[1]}: {m[3]}", flush=True)
                if m[2] == "fail":
                    failed[m[1]] = m[3]
                return True
        run(["/bin/bash", tools / "tools/install.sh", "--check", "--work", build], env, line)
        return failed

    failed = check()
    if "unity" in failed and not set(failed) - {"unity"}:
        if not (args.download_unity and args.accept_unity_terms):
            raise Stop(f"Unity {UNITY} with Mac Build Support (IL2CPP) is needed to build the game. "
                       "Tick it on the setup screen to have it downloaded, or install it with Unity Hub.")
        progress.total += UNITY_MINUTES
        progress.part(UNITY_MINUTES, f"Downloading Unity {UNITY}")
        remove(unity_dir)   # half unpacked by a run that was stopped; the downloads resume
        def line(s):
            if m := re.match(r"@@progress (\d+) (\d+)", s):
                progress.at(int(m[1]) / int(m[2]) * 0.8)
                return True
            if "unpacking" in s:
                progress.text = f"Unpacking Unity {UNITY}"
                progress.at(0.85)
        code, errors = run(["/bin/bash", tools / "tools/get_unity.sh", "--downloads", data / "cache/unity/downloads",
                            "--dest", unity_dir], env, line)
        if code:
            raise Stop(errors[-1] if errors else "Unity could not be downloaded.")
        env["UNITY_EDITOR"] = str(unity_dir / "Unity.app")
        failed = check()
    if "xcode" in failed:
        raise Stop("The Xcode command line tools are missing. Run xcode-select --install in Terminal, "
                   "then press Set Up again.")
    if failed:
        if len(failed) > 1:
            failed.pop("unity", None)
        raise Stop(next(iter(failed.values())))
    remove(built)   # from here on the game is not built

    if source is not None and copy_id.startswith("installed "):
        # keep the game's files, so a later release can build without the player's folder
        progress.total += 4
        progress.part(4, "Copying your game")
        part = build / "game.part"
        remove(part)
        if run(["/bin/cp", "-cR", source.resolve(), part])[0]:   # clones, on the same volume
            remove(part)
            if run(["/bin/cp", "-R", source.resolve(), part])[0]:
                raise Stop("Your game's files could not be copied. Is the drive full?")
        part.rename(build / "game")
        source = None

    stage = 0
    def line(s):
        nonlocal stage
        if m := re.match(r"@@step (\d+) \d+ (.*)", s):
            stage = int(m[1])
            progress.part(STAGES[stage - 1], m[2])
            return True
        if m := re.match(r"\[.*\]\s*([0-9.]+)%", s):   # innoextract's progress bar
            progress.at(float(m[1]) / 100)
            return True
        if m := re.match(r"\s*translated ([0-9,]+)/([0-9,]+)", s):   # then it is compiled
            progress.at(int(m[1].replace(",", "")) / int(m[2].replace(",", "")) * 0.2)
        return s.startswith("@@")
    cmd = ["/bin/bash", tools / "tools/install.sh", "--work", build, "--dest", data]
    cmd += ["--game", source] if source else []
    cmd += ["--fmod", fmod] if fmod else []
    code, errors = run(cmd, env, line)
    if code:
        reason = errors[-1] if errors else "The build stopped. The full log has the details."
        wrong = "fmod" if stage == 2 and fmod else None
        if stage == 3 and re.search(r"installer is damaged|installers? .*found|no GOG installer|^missing ", reason):
            wrong = "game"
        raise Stop(reason, wrong)

    progress.part(0, "Cleaning up")
    for f in build.iterdir():
        if f.name not in KEEP:
            remove(f)
    remove(data / "cache/unity")
    built.write_text(version)
    progress.stop()
    print("progress 1 Ready to play")


# --- play ----------------------------------------------------------------------

def play(data: Path, rest):
    exe = data / f"{GAME}.app/Contents/MacOS" / GAME
    if not exe.is_file():
        print("The game is not built yet: run the setup first.", file=sys.stderr)
        sys.exit(3)
    home, logs = data / "home", data / "logs"
    (home / "Library").mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    for i in range(LOGS - 1, 0, -1):   # Player.log is this run's, Player-1.log the one before
        old = logs / (f"Player-{i - 1}.log" if i > 1 else "Player.log")
        if old.is_file():
            old.replace(logs / f"Player-{i}.log")
    env = dict(os.environ)
    env["CFFIXED_USER_HOME"] = str(home)   # where macOS tells the game its home folder is
    env["SYBERIA_DATA"] = str(data)        # window size and mode (recomp/runtime/rc_player.m)
    os.execve(exe, [str(exe), "-logFile", str(logs / "Player.log"), *rest], env)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--play", action="store_true")
    mode.add_argument("--version", action="store_true")
    ap.add_argument("--game", help="setup_syberia_-_remastered_*.exe, or the installed game's folder")
    ap.add_argument("--fmod", help="FMOD Engine 2.02.21 for Mac (.dmg)")
    ap.add_argument("--data", default=os.environ.get("RECOMPLAUNCHER_DATA"))
    ap.add_argument("--download-unity", action="store_true", help="download Unity when this Mac doesn't have it")
    ap.add_argument("--accept-unity-terms", action="store_true", help="https://unity.com/legal/terms-of-service")
    args, rest = ap.parse_known_args()
    if rest and not args.play:
        ap.error(f"unknown arguments: {' '.join(rest)}")
    if args.version:
        print(build_version())
        return
    if not args.data:
        ap.error("--data is needed (or RECOMPLAUNCHER_DATA)")
    data = Path(args.data).absolute()
    if args.play:
        play(data, rest)
    signal.signal(signal.SIGTERM, on_term)
    progress = Progress()
    try:
        prepare(args, data, progress)
    except Cancelled:   # install.sh stops everything it started
        if child and child.poll() is None:
            child.terminate()
            child.wait()
        sys.exit(143)
    except Stop as e:
        progress.stop()   # the reason is the last line
        print(f"wrong-input {e.wrong} {e}" if e.wrong else str(e), flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
