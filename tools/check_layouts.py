#!/usr/bin/env python3
"""Compare IL2CPP runtime struct layouts: Windows x64 (the game) vs macOS arm64 (our build).

Translated game code reads runtime structures (Il2CppClass, Il2CppObject,
MethodInfo, ...) at the byte offsets the Windows compiler chose. The native
macOS libil2cpp must use the same offsets, or every field access is wrong.

Both layouts come from the libil2cpp headers in the user's own Unity install
(no MSVC needed: clang parses the headers for the Windows target, using tiny
stand-ins for the C library headers, which don't affect struct layout).

    python3 -I tools/check_layouts.py            # reads <work>/unity.env
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# The structures generated code touches directly. A mismatch here is fatal.
CRITICAL = [
    "Il2CppObject", "Il2CppClass", "Il2CppType", "MethodInfo", "FieldInfo",
    "PropertyInfo", "EventInfo", "VirtualInvokeData",
    "Il2CppArray", "Il2CppArraySize", "Il2CppArrayBounds", "Il2CppString",
    "Il2CppDelegate", "Il2CppMulticastDelegate", "Il2CppException",
    "Il2CppReflectionType", "Il2CppReflectionMethod", "Il2CppThread",
    "Il2CppInternalThread", "Il2CppGenericClass", "Il2CppGenericInst",
    "Il2CppGenericContext", "Il2CppGenericMethod", "Il2CppRGCTXData",
    "Il2CppRuntimeInterfaceOffsetPair", "Il2CppImage", "Il2CppAssembly",
    "Il2CppCodeGenModule", "Il2CppCodeRegistration", "Il2CppMetadataRegistration",
    "Il2CppTypedRef", "Il2CppAppDomain", "Il2CppAsyncResult", "Il2CppComObject",
    "Il2CppCodeGenOptions", "Il2CppTokenIndexMethodTuple",
    "Il2CppRange", "Il2CppWindowsRuntimeFactoryTableEntry",
]

PROBE = """\
#include "il2cpp-config.h"
#include "il2cpp-object-internals.h"
#include "il2cpp-class-internals.h"
#include "il2cpp-runtime-metadata.h"
#include "il2cpp-metadata.h"
"""

C_SHIMS = ["string.h", "stdio.h", "wchar.h", "ctype.h", "stdlib.h", "assert.h",
           "limits.h", "math.h", "malloc.h", "errno.h", "time.h", "locale.h"]


def load_env(path: Path) -> dict[str, str]:
    env = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = shlex.split(v)[0] if v else ""
    return env


def dump_layouts(args: list[str]) -> dict[str, dict]:
    """Run clang with -fdump-record-layouts-complete; return {record: layout}."""
    r = subprocess.run(["clang++", *args, "-fsyntax-only", "-Xclang", "-fdump-record-layouts-complete"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("clang failed:\n" + r.stderr[-4000:])
    layouts: dict[str, dict] = {}
    for block in r.stdout.split("*** Dumping AST Record Layout")[1:]:
        lines = [l for l in block.splitlines() if "|" in l]
        if not lines:
            continue
        head = lines[0].split("|", 1)[1].strip()
        m = re.match(r"(?:struct|class|union)\s+(\S+)", head)
        if not m:
            continue
        name = m.group(1)
        if name.startswith("("):
            continue  # unnamed records can't be matched across targets
        fields = []
        size = align = None
        for l in lines[1:]:
            off, rest = l.split("|", 1)
            mm = re.search(r"\[sizeof=(\d+),\s*(?:dsize=\d+,\s*)?align=(\d+)", rest)
            if mm:
                size, align = int(mm.group(1)), int(mm.group(2))
                continue
            off = off.strip()
            depth = (len(rest) - len(rest.lstrip(" "))) // 2
            if depth != 1 or not off:
                continue  # only direct members; nested ones are compared in their own record
            # "type name" -> keep the last identifier as the field name
            decl = rest.strip()
            if re.search(r"\bv(f)?table pointer\)", decl):
                name_ = "<vtable pointer>"  # MSVC says "vftable", Itanium says "vtable"
            else:
                fname = re.findall(r"[A-Za-z_]\w*(?:\s*:\s*\d+)?$", decl)
                name_ = fname[0] if fname else decl
            fields.append({"off": off, "decl": decl, "name": name_})
        if size is not None:
            layouts.setdefault(name, {"size": size, "align": align, "fields": fields})
    return layouts


def main() -> int:
    conf = REPO / ".work.conf"
    if not conf.exists():
        sys.exit("run ./setup.sh first")
    work = Path(load_env(conf)["SYBERIA_WORK"])
    if not (work / "unity.env").exists():
        sys.exit("run tools/find_unity.sh first")
    u = load_env(work / "unity.env")
    il2cpp, lib = Path(u["IL2CPP_DIR"]), Path(u["LIBIL2CPP"])

    tmp = Path(tempfile.mkdtemp(prefix="layouts-"))
    (tmp / "probe.cpp").write_text(PROBE)
    shim = tmp / "winshim"
    shim.mkdir()
    for h in C_SHIMS:
        (shim / h).write_text("#pragma once\n#include <stddef.h>\n#include <stdint.h>\n")
    (shim / "stdio.h").write_text((shim / "stdio.h").read_text() + "typedef struct _iobuf FILE;\n")
    (shim / "assert.h").write_text((shim / "assert.h").read_text() + "#define assert(x) ((void)0)\n")

    common = ["-std=c++11", "-DRUNTIME_IL2CPP", "-DNDEBUG", "-DIL2CPP_MONO_DEBUGGER_DISABLED",
              "-DGC_NOT_DLL", "-DBASELIB_INLINE_NAMESPACE=il2cpp_baselib",
              f"-I{lib}", f"-I{lib}/pch", f"-I{il2cpp}/external/bdwgc/include",
              f"-I{il2cpp}/external/baselib/Include", f"-I{lib}/os/ClassLibraryPAL/brotli/include"]
    sdk = subprocess.run(["xcrun", "--show-sdk-path"], capture_output=True, text=True).stdout.strip()
    mac = ["-arch", "arm64", "-isysroot", sdk, "-mmacosx-version-min=11.0", "-stdlib=libc++",
           "-DTARGET_ARM64", *common, f"-I{il2cpp}/external/baselib/Platforms/OSX/Include",
           str(tmp / "probe.cpp")]
    win = ["--target=x86_64-pc-windows-msvc", "-fms-extensions", "-fms-compatibility",
           "-nostdinc++", "-isystem", str(shim), "-DTARGET_AMD64", *common,
           f"-I{il2cpp}/external/baselib/Platforms/Windows/Include", str(tmp / "probe.cpp")]

    print("==> dumping layouts: macOS arm64")
    L_mac = dump_layouts(mac)
    print("==> dumping layouts: Windows x64")
    L_win = dump_layouts(win)

    shared = sorted(set(L_mac) & set(L_win))
    report = {"records_mac": len(L_mac), "records_win": len(L_win), "compared": len(shared),
              "mismatches": {}, "critical_missing": []}
    for name in shared:
        a, b = L_win[name], L_mac[name]
        diffs = []
        if (a["size"], a["align"]) != (b["size"], b["align"]):
            diffs.append(f"size/align win={a['size']}/{a['align']} mac={b['size']}/{b['align']}")
        fa = {f["name"]: f["off"] for f in a["fields"]}
        fb = {f["name"]: f["off"] for f in b["fields"]}
        for fname in sorted(set(fa) | set(fb), key=lambda n: (fa.get(n) or fb.get(n) or "")):
            if fa.get(fname) != fb.get(fname):
                diffs.append(f"{fname}: win={fa.get(fname, '—')} mac={fb.get(fname, '—')}")
        if diffs:
            report["mismatches"][name] = diffs
    report["critical_missing"] = [c for c in CRITICAL if c not in shared]
    only_win = sorted(set(L_win) - set(L_mac))
    only_mac = sorted(set(L_mac) - set(L_win))

    out = work / "analysis"
    out.mkdir(parents=True, exist_ok=True)
    (out / "layouts.json").write_text(json.dumps(
        {"report": report, "only_win": only_win, "only_mac": only_mac, "win": L_win, "mac": L_mac}, indent=1))

    crit_bad = {k: v for k, v in report["mismatches"].items() if k in CRITICAL}
    print(f"\nrecords: windows {len(L_win)}, macos {len(L_mac)}, compared {len(shared)}")
    print(f"critical structs checked: {len([c for c in CRITICAL if c in shared])}/{len(CRITICAL)}"
          + (f" (not found: {', '.join(report['critical_missing'])})" if report["critical_missing"] else ""))
    print(f"mismatching records: {len(report['mismatches'])} (critical: {len(crit_bad)})")
    for name, diffs in sorted(report["mismatches"].items(), key=lambda kv: kv[0] not in CRITICAL):
        tag = "CRITICAL " if name in CRITICAL else ""
        print(f"  {tag}{name}")
        for d in diffs[:8]:
            print(f"      {d}")
        if len(diffs) > 8:
            print(f"      … {len(diffs) - 8} more")
    if only_win or only_mac:
        print(f"records only on windows: {len(only_win)}, only on macos: {len(only_mac)} (platform-specific types)")
    print(f"\nfull data: {out / 'layouts.json'}")
    return 1 if crit_bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
