#!/usr/bin/env python3
"""Give the game's shaders Metal programs, at setup, into the work folder.

    convert_assets.py <Game>_Data <out dir> [--tools DIR] [--validate] [--only NAME...]

Reads every serialized file of your copy's data folder, converts the D3D11
programs of each Shader to Metal (metal_shaders.py) and writes the files that
changed, whole, to <out dir> under the same relative paths. tools/make_app.sh
puts those in the app instead of the originals. Your copy is never written.

HLSLcc results are cached in <out dir>/hlslcc-cache.sqlite, keyed by input
and tool build, so a rerun only translates what changed. --validate compiles
every distinct Metal program with the Metal framework (metal_check), as the
player will at load time. ComputeShaders get a Metal variant next to their
D3D11 ones (metal_shaders.convert_compute).

BuildSettings (in globalgamemanagers) lists the graphics APIs the game was
built for, D3D12 and D3D11 here. The player sets up its window for the first
of them it supports and falls back to the null renderer otherwise, so Metal
is put in their place. PlayerSettings, in the same file, gets Retina support.
Our code; no game data.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import UnityPy                                    # noqa: E402
from UnityPy.enums import ClassIDType             # noqa: E402

import metal_shaders as ms                        # noqa: E402
import unity_blob as ub                           # noqa: E402


class CachedTranslator(ms.Translator):
    """ms.Translator with results kept in SQLite between runs."""

    def __init__(self, tool: str, db_path: str, **kw):
        super().__init__(tool, **kw)
        with open(tool, "rb") as f:
            self.salt = hashlib.sha1(f.read() + str(self.flags).encode()).digest()
        self.db = sqlite3.connect(db_path)
        self.db.execute("create table if not exists r (k blob primary key, v blob)")
        self.hits = self.misses = 0

    def run(self, blobs: list) -> list:
        keys = [hashlib.sha1(self.salt + b).digest() for b in blobs]
        out, todo = [None] * len(blobs), []
        for i, k in enumerate(keys):
            row = self.db.execute("select v from r where k = ?", (k,)).fetchone()
            if row:
                out[i] = json.loads(zlib.decompress(row[0]))
                self.hits += 1
            else:
                todo.append(i)
        if todo:
            self.misses += len(todo)
            res = super().run([blobs[i] for i in todo])
            for i, r in zip(todo, res):
                out[i] = r
                if not r.get("error", "").startswith("hlslcc crashed"):
                    self.db.execute("insert or replace into r values (?, ?)",
                                    (keys[i], zlib.compress(json.dumps(r).encode(), 6)))
            self.db.commit()
            self.cache.clear()      # the database is the cache; keep memory flat
        return out


def data_files(data: str) -> list:
    """Serialized files of a player data folder, relative paths."""
    out = []
    for name in sorted(os.listdir(data)):
        p = os.path.join(data, name)
        if not os.path.isfile(p) or name.endswith((".resS", ".resource", ".json", ".config", ".info")):
            continue
        if name == "globalgamemanagers" or name.endswith(".assets") or name.startswith("level"):
            out.append(name)
    res = os.path.join(data, "Resources")
    if os.path.isfile(os.path.join(res, "unity_builtin_extra")):
        out.append("Resources/unity_builtin_extra")
    return out


GFX_METAL = 16              # GfxDeviceRenderer kGfxRendererMetal


def patch_build_settings(env) -> int:
    """List Metal as the only graphics API in BuildSettings. Returns how many
    objects changed."""
    n = 0
    for o in env.objects:
        if o.type != ClassIDType.BuildSettings:
            continue
        t = o.read_typetree()
        if t.get("m_GraphicsAPIs") != [GFX_METAL]:
            t["m_GraphicsAPIs"] = [GFX_METAL]
            o.save_typetree(t)
            n += 1
    return n


def patch_player_settings(env) -> int:
    """Turn on Mac Retina support in PlayerSettings (off in a Windows build).
    Without it the player counts the screen in points: it offers no resolution
    above them and lets macOS scale the picture up. Returns how many objects
    changed."""
    n = 0
    for o in env.objects:
        if o.type != ClassIDType.PlayerSettings:
            continue
        t = o.read_typetree()
        if not t["macRetinaSupport"]:
            t["macRetinaSupport"] = True
            o.save_typetree(t)
            n += 1
    return n


def metal_sources(tree: dict) -> list:
    srcs = []
    for e in ub.split_entries(ms._segments(tree, 0)):
        if len(e) >= 8 and struct.unpack_from("<II", e, 0) in ((ub.VERSION, ub.METAL_VS), (ub.VERSION, ub.METAL_FS)):
            srcs.append(ub.metal_source(ub.Program.decode(e).code))
    return srcs


def validate(tool: str, sources: dict, workers: int) -> dict:
    """{source: label} -> {source: error message} for those that do not compile."""
    items = list(sources)
    chunks = [items[i::workers] for i in range(workers)]
    errors = {}

    def run(chunk):
        data = b"".join(struct.pack("<I", len(s.encode())) + s.encode() for s in chunk)
        out = subprocess.run([tool, "-b"], input=data, capture_output=True).stdout.decode()
        for line in out.splitlines():
            if line.startswith("error "):
                idx, msg = line[6:].split(":", 1)
                errors[chunk[int(idx)]] = msg.strip().replace("\\n", "\n")

    th = [threading.Thread(target=run, args=(c,)) for c in chunks if c]
    for t in th:
        t.start()
    for t in th:
        t.join()
    return errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("data", help="the game's <Game>_Data folder (read only)")
    ap.add_argument("out", help="where converted files go")
    ap.add_argument("--tools", default=None, help="folder with hlslcc_tool and metal_check")
    ap.add_argument("--validate", action="store_true", help="compile every Metal program with the Metal framework")
    ap.add_argument("--only", nargs="*", help="convert only these data files (relative names)")
    ap.add_argument("--jobs", type=int, default=0)
    a = ap.parse_args()

    UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f2"
    tools = a.tools or os.path.join(os.path.dirname(os.path.abspath(a.out)), "tools", "hlslcc")
    os.makedirs(a.out, exist_ok=True)
    tr = CachedTranslator(os.path.join(tools, "hlslcc_tool"), os.path.join(a.out, "hlslcc-cache.sqlite"),
                          workers=a.jobs)
    total = ms.Stats()
    manifest = {"files": {}, "errors": {}}
    sources = {}
    t_start = time.time()
    for rel in a.only or data_files(a.data):
        src = os.path.join(a.data, rel)
        dst = os.path.join(a.out, rel)
        t0 = time.time()
        env = UnityPy.load(src)
        objs = [o for o in env.objects if o.type == ClassIDType.Shader]
        cobjs = [o for o in env.objects if o.type == ClassIDType.ComputeShader]
        settings = patch_build_settings(env) + patch_player_settings(env)
        if not objs and not cobjs and not settings:
            continue
        changed = 0
        fstats = ms.Stats()
        results = ms.convert_shaders([o.read_typetree() for o in objs], tr) if objs else []
        for o, (nt, st) in zip(objs, results):
            fstats.add(st)
            if nt is None:
                continue
            o.save_typetree(nt)
            changed += 1
            if a.validate:
                for s in metal_sources(nt):
                    sources.setdefault(s, f"{rel}: {nt['m_ParsedForm']['m_Name']}")
        cresults = ms.convert_compute([o.read_typetree() for o in cobjs], tr) if cobjs else []
        for o, (nt, st) in zip(cobjs, cresults):
            fstats.add(st)
            if nt is None:
                continue
            o.save_typetree(nt)
            changed += 1
            if a.validate:
                for v in nt["variants"]:
                    if v["targetRenderer"] != ms.RENDERER_METAL:
                        continue
                    for k in v["kernels"]:
                        for uv in k["uniqueVariants"]:
                            code = bytes(uv["code"])
                            if code:
                                sources.setdefault(code[20:].decode("utf8"), f"{rel}: {nt['m_Name']}/{k['name']}")
        total.add(fstats)
        if changed or settings:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = dst + ".tmp"
            with open(tmp, "wb") as f:
                f.write(env.file.save())
            os.replace(tmp, dst)
        if changed or settings:
            manifest["files"][rel] = {"shaders": changed, "programs": fstats.programs, "failed": fstats.failed,
                                      "dropped": fstats.dropped, "build_settings": bool(settings)}
        print(f"  {rel}: {changed} shaders, {fstats.programs} programs/kernels, {fstats.failed} not converted, "
              f"{fstats.dropped} dropped{', set up for Metal and Retina' if settings else ''} "
              f"({time.time() - t0:.0f}s)", flush=True)
    manifest["errors"] = dict(sorted(total.errors.items(), key=lambda kv: -kv[1]))
    print(f"shaders: {total.programs} programs, {total.failed} not converted, {total.dropped} in geometry passes "
          f"dropped; HLSLcc cache {tr.hits} hits, {tr.misses} new ({time.time() - t_start:.0f}s)")
    for k, v in list(manifest["errors"].items())[:10]:
        print(f"  {v:6}  {k}")
    rc = 0
    if a.validate and sources:
        t0 = time.time()
        errs = validate(os.path.join(tools, "metal_check"), sources, a.jobs or os.cpu_count() or 4)
        kinds = collections.Counter(m.splitlines()[0][:160] for m in errs.values())
        print(f"metal: {len(sources) - len(errs)} of {len(sources)} distinct programs compile ({time.time() - t0:.0f}s)")
        for k, v in kinds.most_common(10):
            print(f"  {v:6}  {k}")
        manifest["metal_errors"] = {sources[s]: m for s, m in list(errs.items())[:200]}
        rc = 1 if errs else 0
    mpath = os.path.join(a.out, "manifest.json")
    if a.only and os.path.isfile(mpath):
        # a partial run updates the files it did and keeps the rest of the last manifest
        with open(mpath) as f:
            old = json.load(f)
        old["files"].update(manifest["files"])
        for k in ("errors", "metal_errors"):
            old.setdefault(k, {}).update(manifest.get(k, {}))
        manifest = old
    with open(mpath, "w") as f:
        json.dump(manifest, f, indent=1)
    return rc


if __name__ == "__main__":
    sys.exit(main())
