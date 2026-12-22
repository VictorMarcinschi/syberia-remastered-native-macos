#!/usr/bin/env python3
"""Turn the icon in your copy's <Game>.exe into a macOS .icns.

    python3 -I tools/game_icon.py <Game>.exe <out.icns>

Reads the first icon group of the executable's resources (what Explorer
shows), writes each size as PNG, and packs them with macOS's iconutil. Only
the standard library is used. The icon goes into the app you build; it is
never written to this repository.
"""
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

RT_ICON, RT_GROUP_ICON = 3, 14
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# iconset names by pixel size
NAMES = {16: ["16x16"], 32: ["16x16@2x", "32x32"], 64: ["32x32@2x"], 128: ["128x128"],
         256: ["128x128@2x", "256x256"], 512: ["256x256@2x", "512x512"], 1024: ["512x512@2x"]}


def resources(d: bytes) -> dict:
    """{(type, id): [data, ...]} of a PE file's resource section."""
    if d[:2] != b"MZ":
        raise ValueError("not a Windows executable")
    pe = struct.unpack_from("<I", d, 0x3C)[0]
    if d[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not a Windows executable")
    nsec, optsize = struct.unpack_from("<H12xH", d, pe + 6)
    opt = pe + 24
    dirs = opt + (112 if struct.unpack_from("<H", d, opt)[0] == 0x20B else 96)
    rsrc = struct.unpack_from("<I", d, dirs + 8 * 2)[0]
    secs = [struct.unpack_from("<8xIIII", d, opt + optsize + 40 * i) for i in range(nsec)]

    def offset(rva):
        for vsize, va, rawsize, raw in secs:
            if va <= rva < va + max(vsize, rawsize):
                return rva - va + raw
        raise ValueError(f"address {rva:#x} is in no section")

    if not rsrc:
        return {}
    base, out = offset(rsrc), {}

    def walk(at, path):
        named, ids = struct.unpack_from("<HH", d, base + at + 12)
        for i in range(named + ids):
            key, val = struct.unpack_from("<II", d, base + at + 16 + 8 * i)
            if val & 0x80000000 and len(path) < 3:
                walk(val & 0x7FFFFFFF, path + (key,))
            else:
                rva, size = struct.unpack_from("<II", d, base + val)
                out.setdefault((path + (key,))[:2], []).append(d[offset(rva):offset(rva) + size])

    walk(0, ())
    return out


def png(width: int, height: int, rgba: bytes) -> bytes:
    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))
    rows = b"".join(b"\0" + rgba[y * width * 4:(y + 1) * width * 4] for y in range(height))
    return (PNG_MAGIC + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def image(data: bytes):
    """(size, PNG) of one RT_ICON; None if it isn't square 32-bit colour."""
    if data[:8] == PNG_MAGIC:
        w, h = struct.unpack_from(">II", data, 16)
        return (w, data) if w == h else None
    hdr, w, h, _, bpp, comp = struct.unpack_from("<IiiHHI", data)
    h //= 2                               # the colour rows, then the 1-bit mask
    if bpp != 32 or comp != 0 or w != h or len(data) < hdr + w * h * 4:
        return None
    rows = [data[hdr + y * w * 4:hdr + (y + 1) * w * 4] for y in reversed(range(h))]   # bottom-up
    px = bytearray(b"".join(rows))
    px[0::4], px[2::4] = px[2::4], px[0::4]   # BGRA -> RGBA
    return w, png(w, h, bytes(px))


def icons(exe: bytes) -> dict:
    """{size: PNG} of the executable's first icon group."""
    res = resources(exe)
    groups = [k for k in res if k[0] == RT_GROUP_ICON]
    if not groups:
        return {}
    group, out = res[groups[0]][0], {}
    for i in range(struct.unpack_from("<H", group, 4)[0]):
        ident = struct.unpack_from("<H", group, 6 + 14 * i + 12)[0]
        for data in res.get((RT_ICON, ident), []):
            if im := image(data):
                out[im[0]] = im[1]
    return out


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: game_icon.py <Game>.exe <out.icns>")
    try:
        found = icons(Path(sys.argv[1]).read_bytes())
    except (OSError, ValueError, struct.error) as e:
        sys.exit(f"cannot read {sys.argv[1]}: {e}")
    usable = sorted(s for s in found if s in NAMES)
    if not usable:
        sys.exit(f"no usable icon in {sys.argv[1]}")
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "icon.iconset"
        iconset.mkdir()
        for size in usable:
            for name in NAMES[size]:
                (iconset / f"icon_{name}.png").write_bytes(found[size])
        subprocess.run(["/usr/bin/iconutil", "-c", "icns", "-o", sys.argv[2], str(iconset)], check=True)
    print("icon sizes: " + ", ".join(map(str, usable)))


if __name__ == "__main__":
    main()
