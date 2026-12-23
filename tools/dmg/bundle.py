#!/usr/bin/env python3
"""Make relocatable copies of the toolchain's helper programs for the installer.

  bundle.py python <venv python> <out>    Python + the venv's packages -> <out>
  bundle.py binary <program> <bin> <lib>  a program (innoextract) -> <bin>, its libraries -> <lib>

Libraries outside macOS (Homebrew's, pyenv's) are copied in and every
reference to them is rewritten relative to the file that makes it
(@loader_path / @executable_path), so the copy runs from any folder on a Mac
without Homebrew. Every changed Mach-O file is signed again (ad hoc).
Only open-source programs and packages go in; their licences are collected
by tools/dmg/make_release.sh.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

SYSTEM = ("/usr/lib/", "/System/")
# Python modules the toolchain does not use, left out with what they link
# (readline and gdbm are GPL; ssl and hashlib would bring OpenSSL; hashlib
# falls back to its built-in algorithms)
SKIP_MODULES = ("readline", "_tkinter", "_curses", "_curses_panel", "_ssl", "_hashlib", "_dbm", "_gdbm")
SKIP_STDLIB = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "site-packages", "__pycache__", "lib2to3"}
# fmod_toolkit carries FMOD's own libfmod.dylib (not ours to pass on; FMOD is an
# input you download); UnityPy needs it, and pyfmodex, only to export audio
SKIP_PACKAGES = ("pip", "setuptools", "_distutils_hack", "distutils-precedence.pth", "__pycache__",
                 "fmod_toolkit", "pyfmodex")


def run(*cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw).stdout


def is_macho(p: Path) -> bool:
    if p.is_symlink() or not p.is_file():
        return False
    with open(p, "rb") as f:
        return f.read(4) in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


def deps(p: Path):
    out = run("otool", "-L", str(p)).splitlines()[1:]
    return [l.strip().split(" (")[0] for l in out if l.strip() and not l.strip().endswith(":")]


def own_id(p: Path):
    out = run("otool", "-D", str(p)).splitlines()[1:]
    return out[0].strip() if out else None


def bundle_libs(files, libdir: Path):
    """Copy the non-system libraries `files` link to into libdir; rewrite references."""
    libdir.mkdir(parents=True, exist_ok=True)
    todo, seen, changed = list(files), set(), set()
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        me = own_id(f)
        for d in deps(f):
            if d.startswith(SYSTEM) or d.startswith("@") or d == me:
                continue
            src = Path(os.path.realpath(d))
            dst = libdir / Path(d).name
            if not dst.exists():
                shutil.copy2(src, dst)
                dst.chmod(0o755)
                run("install_name_tool", "-id", f"@loader_path/{dst.name}", str(dst))
                changed.add(dst)
                todo.append(dst)
            rel = os.path.relpath(dst, f.parent)
            run("install_name_tool", "-change", d, f"@loader_path/{rel}", str(f))
            changed.add(f)
    return changed


def sign(files):
    for f in sorted(files):
        run("codesign", "-f", "-s", "-", str(f))


def check_clean(paths):
    bad = []
    for p in paths:
        if is_macho(p):
            me = own_id(p)
            for d in deps(p):
                if not (d.startswith(SYSTEM) or d.startswith("@") or d == me):
                    bad.append(f"{p}: {d}")
    if bad:
        sys.exit("still linked outside the bundle:\n  " + "\n  ".join(bad))


def bundle_python(venv_py: Path, out: Path):
    info = run(str(venv_py), "-I", "-c",
               "import sys, sysconfig; print(sys.base_prefix); print(sysconfig.get_python_version()); "
               "print(sysconfig.get_paths()['purelib'])").splitlines()
    base, ver, site = Path(info[0]), info[1], Path(info[2])
    if out.exists():
        shutil.rmtree(out)
    (out / "bin").mkdir(parents=True)
    exe = out / "bin" / f"python{ver}"
    shutil.copy2(base / "bin" / f"python{ver}", exe)
    (out / "bin" / "python3").symlink_to(exe.name)
    lib = out / "lib"
    stdlib = lib / f"python{ver}"

    def ignore(d, names):
        skip = {n for n in names if n in SKIP_STDLIB or n.endswith((".a", ".pyc"))}
        if Path(d).name == "lib-dynload":
            skip |= {n for n in names if n.split(".")[0] in SKIP_MODULES}
        return skip
    shutil.copytree(base / "lib" / f"python{ver}", stdlib, ignore=ignore, symlinks=True)
    shutil.copytree(site, stdlib / "site-packages", symlinks=True,
                    ignore=lambda d, names: {n for n in names if n.startswith(SKIP_PACKAGES) or n.endswith(".pyc")})
    # libpython: the interpreter links it by its absolute pyenv path
    libpy = next((base / "lib").glob(f"libpython{ver}*.dylib"), None)
    changed = {exe}
    if libpy:
        dst = lib / libpy.name
        shutil.copy2(libpy, dst)
        dst.chmod(0o755)
        run("install_name_tool", "-id", f"@rpath/{dst.name}", str(dst))
        for d in deps(exe):
            if Path(d).name == libpy.name:
                run("install_name_tool", "-change", d, f"@executable_path/../lib/{dst.name}", str(exe))
        changed.add(dst)
    machos = [p for p in out.rglob("*") if is_macho(p)]
    changed |= bundle_libs(machos, lib)
    sign(changed)
    check_clean(out.rglob("*"))
    # it runs, from where it is, with its own packages
    got = run(str(out / "bin" / "python3"), "-I", "-c",
              "import sys, iced_x86, UnityPy, lz4, lzma, decimal; print(sys.prefix)").strip()
    if Path(got).resolve() != out.resolve():
        sys.exit(f"bundled python thinks its prefix is {got}")
    print(f"python {ver} -> {out} ({sum(f.stat().st_size for f in out.rglob('*') if f.is_file()) >> 20} MB)")


def bundle_binary(prog: Path, bindir: Path, libdir: Path):
    bindir.mkdir(parents=True, exist_ok=True)
    dst = bindir / prog.name
    shutil.copy2(os.path.realpath(prog), dst)
    dst.chmod(0o755)
    changed = bundle_libs([dst], libdir) | {dst}
    sign(changed)
    check_clean([dst, *libdir.iterdir()])
    run(str(dst), "--version")
    print(f"{prog.name} -> {dst} ({len(changed) - 1} libraries)")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "python":
        bundle_python(Path(sys.argv[2]), Path(sys.argv[3]))
    elif len(sys.argv) == 5 and sys.argv[1] == "binary":
        bundle_binary(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]))
    else:
        sys.exit(__doc__)
