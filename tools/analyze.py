#!/usr/bin/env python3
"""Analyse a user-supplied Syberia - Remastered install for a native arm64 port.

Reads only the game folder given on the command line and writes a report to
--out (which must be outside this repository). Standard library only; the
optional --isa census uses Xcode's llvm-objdump.

    python3 -I tools/analyze.py <game dir> --out <dir> [--isa]
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# What each shipped native plugin needs for a macOS arm64 build.
PLUGIN_PLAN = {
    "fmodstudio.dll": ("replace", "FMOD Studio API for macOS, same version (free download from fmod.com, user-supplied)"),
    "resonanceaudio.dll": ("rebuild", "Resonance Audio is open source (Apache-2.0); build the FMOD plugin for arm64"),
    "MetaXRAudioFMOD.dll": ("replace", "Meta XR Audio SDK FMOD plugin for macOS, if Meta ships one; otherwise stub (spatial audio falls back)"),
    "AudioPluginAxelF.dll": ("investigate", "Unity native audio plugin; check what it does, rebuild or stub"),
    "Galaxy64.dll": ("stub", "GOG Galaxy SDK (achievements/cloud); stub it out, the game runs without Galaxy"),
    "GalaxyCSharpGlue.dll": ("stub", "Galaxy C# glue; stub together with Galaxy64"),
    "Microsoft.Xbox.Services.GDK.C.Thunks.dll": ("stub", "Xbox GDK services; not used on Mac, stub"),
    "XGameRuntime.Thunks.dll": ("stub", "Xbox GDK runtime; stub"),
    "XCurl.dll": ("stub", "Xbox GDK HTTP; stub"),
    "libHttpClient.GDK.dll": ("stub", "Xbox GDK HTTP client; stub"),
}


# --------------------------------------------------------------------------- PE
class PE:
    def __init__(self, path: Path):
        self.path = path
        self.data = path.read_bytes()
        d = self.data
        if d[:2] != b"MZ":
            raise ValueError(f"{path.name}: not a PE file")
        pe = struct.unpack_from("<I", d, 0x3C)[0]
        if d[pe:pe + 4] != b"PE\0\0":
            raise ValueError(f"{path.name}: bad PE signature")
        self.machine, nsec, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", d, pe + 4)
        opt = pe + 24
        if struct.unpack_from("<H", d, opt)[0] != 0x20B:
            raise ValueError(f"{path.name}: not PE32+ (64-bit)")
        self.image_base = struct.unpack_from("<Q", d, opt + 24)[0]
        ndirs = struct.unpack_from("<I", d, opt + 108)[0]
        self.dirs = [struct.unpack_from("<II", d, opt + 112 + 8 * i) for i in range(ndirs)]
        self.sections = []
        sec = opt + opt_size
        for i in range(nsec):
            name, vsize, va, rsize, raw = struct.unpack_from("<8sIIII", d, sec + 40 * i)
            chars = struct.unpack_from("<I", d, sec + 40 * i + 36)[0]
            self.sections.append({
                "name": name.rstrip(b"\0").decode("latin-1"),
                "va": va, "vsize": vsize, "raw": raw, "rsize": rsize,
                "exec": bool(chars & 0x20000000),
                "write": bool(chars & 0x80000000),
            })

    def off(self, rva: int) -> int:
        for s in self.sections:
            if s["va"] <= rva < s["va"] + max(s["vsize"], s["rsize"]):
                return s["raw"] + rva - s["va"]
        raise ValueError(f"rva {rva:#x} not in any section")

    def cstr(self, rva: int) -> str:
        o = self.off(rva)
        return self.data[o:self.data.index(b"\0", o)].decode("latin-1")

    def section_of(self, rva: int) -> str | None:
        for s in self.sections:
            if s["va"] <= rva < s["va"] + s["vsize"]:
                return s["name"]
        return None

    def imports(self) -> dict[str, list[str]]:
        rva, size = self.dirs[1]
        out: dict[str, list[str]] = {}
        if not rva:
            return out
        p = self.off(rva)
        while True:
            oft, _, _, name, ft = struct.unpack_from("<IIIII", self.data, p)
            if not (oft or name or ft):
                break
            dll = self.cstr(name)
            funcs = []
            t = self.off(oft or ft)
            while True:
                v = struct.unpack_from("<Q", self.data, t)[0]
                if not v:
                    break
                funcs.append(f"#{v & 0xFFFF}" if v >> 63 else self.cstr((v & 0x7FFFFFFF) + 2))
                t += 8
            out[dll] = funcs
            p += 20
        return out

    def iat_slots(self) -> dict[int, str]:
        """IAT slot RVA -> "dll!function"."""
        rva, _ = self.dirs[1]
        out: dict[int, str] = {}
        if not rva:
            return out
        p = self.off(rva)
        while True:
            oft, _, _, name, ft = struct.unpack_from("<IIIII", self.data, p)
            if not (oft or name or ft):
                break
            dll = self.cstr(name)
            t, slot = self.off(oft or ft), ft
            while True:
                v = struct.unpack_from("<Q", self.data, t)[0]
                if not v:
                    break
                out[slot] = dll + "!" + (f"#{v & 0xFFFF}" if v >> 63 else self.cstr((v & 0x7FFFFFFF) + 2))
                t += 8
                slot += 8
            p += 20
        return out

    def exports(self) -> list[str]:
        rva, size = self.dirs[0]
        if not rva:
            return []
        p = self.off(rva)
        n_names, names = struct.unpack_from("<I", self.data, p + 24)[0], struct.unpack_from("<I", self.data, p + 32)[0]
        no = self.off(names)
        return [self.cstr(struct.unpack_from("<I", self.data, no + 4 * i)[0]) for i in range(n_names)]

    def functions(self) -> list[tuple[int, int]]:
        """(begin, end) RVAs from the x64 exception directory (.pdata)."""
        rva, size = self.dirs[3]
        if not rva:
            return []
        p = self.off(rva)
        return [struct.unpack_from("<II", self.data, p + 12 * i)[:2] for i in range(size // 12)]

    def pdata_entries(self) -> list[tuple[int, int, int]]:
        """(begin, end, unwind info) RVAs of every .pdata entry."""
        rva, size = self.dirs[3]
        if not rva:
            return []
        p = self.off(rva)
        return [struct.unpack_from("<III", self.data, p + 12 * i) for i in range(size // 12)]

    def chained_functions(self) -> set[int]:
        """Begin RVAs of .pdata entries whose unwind info is chained
        (UNW_FLAG_CHAININFO): split-off parts of another function."""
        rva, size = self.dirs[3]
        if not rva:
            return set()
        p, out = self.off(rva), set()
        for i in range(size // 12):
            begin, _, unwind = struct.unpack_from("<III", self.data, p + 12 * i)
            if unwind & 1:          # points at another pdata entry
                out.add(begin)
                continue
            try:
                if self.data[self.off(unwind)] >> 3 & 4:
                    out.add(begin)
            except (ValueError, IndexError):
                pass
        return out


# ----------------------------------------------------------------- helpers
def unity_version(ggm: Path) -> str | None:
    m = re.search(rb"(20\d\d\.\d+\.\d+[abfpx]\d+|6000\.\d+\.\d+[abfpx]\d+)", ggm.read_bytes()[:65536])
    return m.group(1).decode() if m else None


def metadata_version(meta: Path) -> int | None:
    head = meta.read_bytes()[:8]
    magic, ver = struct.unpack("<Ii", head)
    return ver if magic == 0xFAB11BAF else None


def file_version_strings(path: Path) -> list[str]:
    data = path.read_bytes()
    found = set(m.group(0).decode() for m in re.finditer(rb"\b2\.0[0-9]\.[0-9]{2}\b", data))
    return sorted(found)[:5]


def isa_census(pe: PE, section: str) -> dict:
    """Count x86-64 mnemonics in one code section with llvm-objdump."""
    objdump = shutil.which("llvm-objdump")
    if not objdump:
        r = subprocess.run(["xcrun", "-f", "llvm-objdump"], capture_output=True, text=True)
        objdump = r.stdout.strip() if r.returncode == 0 else None
    if not objdump:
        return {"error": "llvm-objdump not found (install Xcode)"}
    s = next(x for x in pe.sections if x["name"] == section)
    start = pe.image_base + s["va"]
    cmd = [objdump, "-d", "--no-show-raw-insn", "--no-leading-addr", "--x86-asm-syntax=intel",
           f"--start-address={start:#x}", f"--stop-address={start + s['vsize']:#x}", str(pe.path)]
    counts: collections.Counter[str] = collections.Counter()
    gs = 0
    total = 0
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors="replace") as proc:
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.lstrip(" ")
            if not line.startswith("\t"):
                continue  # labels, headers, "..." zero-fill markers
            parts = line.split()
            if not parts:
                continue
            mn = parts[0]
            if mn in ("rep", "repne", "lock") and len(parts) > 1:
                mn = f"{mn} {parts[1]}"
            counts[mn] += 1
            total += 1
            if "gs:" in line:
                gs += 1
    classes = collections.Counter()
    for mn, c in counts.items():
        base = mn.split()[-1]
        if base.startswith("v"):
            classes["avx"] += c
        elif base.startswith("f") and base not in ("fence",):
            classes["x87"] += c
        elif re.search(r"(ps|pd|ss|sd)$", base) or base.startswith(("p", "movd", "movq", "cvt", "ucomi", "comi")):
            classes["sse"] += c
        elif mn.startswith(("rep", "lock")):
            classes["rep/lock"] += c
        else:
            classes["integer/control"] += c
    return {
        "section": section,
        "instructions": total,
        "distinct_mnemonics": len(counts),
        "gs_segment_accesses": gs,
        "classes": dict(classes),
        "top": counts.most_common(40),
    }


# -------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("game", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--isa", action="store_true", help="count x86-64 instructions in the IL2CPP code (slow)")
    a = ap.parse_args()

    game, out = a.game.resolve(), a.out.resolve()
    if out == REPO or REPO in out.parents:
        sys.exit("error: --out must be outside the repository")
    out.mkdir(parents=True, exist_ok=True)
    data = game / "SyberiaHD_Data"

    rep: dict = {"game_dir": str(game)}
    bd = game / "build_data.txt"
    if bd.exists():
        m = re.search(r"Version:\s*(\S+)", bd.read_text(errors="replace"))
        rep["build"] = m.group(1) if m else None
    rep["unity_version"] = unity_version(data / "globalgamemanagers")
    rep["il2cpp_metadata_version"] = metadata_version(data / "il2cpp_data/Metadata/global-metadata.dat")

    bins = {}
    ga = None
    for name in ("GameAssembly.dll", "UnityPlayer.dll", "baselib.dll"):
        pe = PE(game / name)
        if name == "GameAssembly.dll":
            ga = pe
        funcs = pe.functions()
        per_sec = collections.Counter(pe.section_of(b) for b, _ in funcs)
        imps = pe.imports()
        exps = pe.exports()
        bins[name] = {
            "size_mb": round(len(pe.data) / 2**20, 1),
            "machine": hex(pe.machine),
            "sections": [{k: (hex(v) if k in ("va", "vsize") else v) for k, v in s.items() if k != "raw" and k != "rsize"} for s in pe.sections],
            "functions_pdata": len(funcs),
            "functions_per_section": dict(per_sec),
            "code_bytes_per_section": {s["name"]: s["vsize"] for s in pe.sections if s["exec"]},
            "imports": {k: len(v) for k, v in sorted(imps.items(), key=lambda kv: -len(kv[1]))},
            "imports_total": sum(len(v) for v in imps.values()),
            "exports_total": len(exps),
            "il2cpp_api_exports": sum(1 for e in exps if e.startswith("il2cpp_")),
        }
        (out / f"{name}.imports.json").write_text(json.dumps(imps, indent=1))
    rep["binaries"] = bins

    plugins = []
    pdir = data / "Plugins/x86_64"
    for p in sorted(pdir.glob("*.dll")) if pdir.exists() else []:
        action, note = PLUGIN_PLAN.get(p.name, ("investigate", "unknown plugin"))
        entry = {"name": p.name, "size_kb": p.stat().st_size // 1024, "action": action, "note": note}
        if p.name.startswith("fmod"):
            entry["version_strings"] = file_version_strings(p)
        plugins.append(entry)
    rep["plugins"] = plugins

    if a.isa and ga is not None:
        print("  counting instructions in the il2cpp section (a few minutes)...", flush=True)
        rep["isa"] = isa_census(ga, "il2cpp")

    (out / "report.json").write_text(json.dumps(rep, indent=2))
    (out / "report.md").write_text(render_md(rep))
    print((out / "report.md").read_text())
    return 0


def render_md(r: dict) -> str:
    L = ["# Syberia - Remastered: native port analysis", ""]
    L += [f"- Build: `{r.get('build')}`",
          f"- Unity: `{r.get('unity_version')}`",
          f"- IL2CPP metadata version: `{r.get('il2cpp_metadata_version')}`", ""]
    L += ["## Binaries", "", "| File | MB | Functions (.pdata) | Win32 imports | il2cpp_* exports |", "|---|---|---|---|---|"]
    for n, b in r["binaries"].items():
        L.append(f"| {n} | {b['size_mb']} | {b['functions_pdata']:,} | {b['imports_total']} | {b['il2cpp_api_exports']} |")
    ga = r["binaries"]["GameAssembly.dll"]
    L += ["", "GameAssembly functions by section: " +
          ", ".join(f"`{k}` {v:,}" for k, v in ga["functions_per_section"].items()),
          "", "GameAssembly code bytes: " +
          ", ".join(f"`{k}` {v/2**20:.1f} MB" for k, v in ga["code_bytes_per_section"].items()),
          "", "GameAssembly imports by DLL: " + ", ".join(f"{k} {v}" for k, v in ga["imports"].items()), ""]
    L += ["## Native plugins", "", "| Plugin | KB | Action | Note |", "|---|---|---|---|"]
    for p in r["plugins"]:
        extra = f" (found versions: {', '.join(p['version_strings'])})" if p.get("version_strings") else ""
        L.append(f"| {p['name']} | {p['size_kb']} | {p['action']} | {p['note']}{extra} |")
    if "isa" in r:
        i = r["isa"]
        L += ["", "## x86-64 instruction census (`il2cpp` section)", ""]
        if "error" in i:
            L.append(i["error"])
        else:
            L += [f"- Instructions: {i['instructions']:,} ({i['distinct_mnemonics']} distinct mnemonics)",
                  f"- `gs:` segment accesses (Windows TEB/TLS): {i['gs_segment_accesses']:,}",
                  "- Classes: " + ", ".join(f"{k} {v:,}" for k, v in sorted(i["classes"].items(), key=lambda kv: -kv[1])),
                  "", "Top mnemonics: " + ", ".join(f"`{m}` {c:,}" for m, c in i["top"])]
    L.append("")
    return "\n".join(L)


if __name__ == "__main__":
    raise SystemExit(main())
