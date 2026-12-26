#!/usr/bin/env python3
"""Build a test photo library for the iPod Video 5G/5.5G and install it on a COPY.

Python 3.10+ and Pillow. No iTunes, libgpod DLL, device, USB or network required.
On import, ipod-boot's existing FAT32 writer must be available. The input image
must be offline and have no existing photo library. Never flashes hardware.

Format reference: gtkpod/libgpod, main at 7982c5554f78dde47fd006afbeff659201d6db3d
(src/itdb_device.c, src/db-itunes-parser.h, src/db-artwork-writer.c,
src/itdb_photoalbum.c and src/ithumb-writer.c). This is an independent,
restricted serializer for the four Video-era photo formats, not a libgpod port.
"""
from __future__ import annotations

import argparse
from array import array
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

try:
    from PIL import Image, ImageDraw, ImageOps
except ImportError:
    raise SystemExit("Install Pillow first: python -m pip install Pillow")

QVGA = (320, 240)
MAC_EPOCH = 2082844800
MAX_CONTAINER = 256_000_000
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
PHOTO_DB = Path("Photos") / "Photo Database"


@dataclass(frozen=True)
class Format:
    id: int
    width: int
    height: int
    encoding: str

    @property
    def size(self) -> int:
        return self.width * self.height * 2


# Both Video generations use the same four photo representations.
FORMATS = (
    Format(1036, 50, 41, "RGB565-LE"),
    Format(1015, 130, 88, "RGB565-LE"),
    Format(1024, 320, 240, "RGB565-LE"),
    Format(1019, 720, 480, "UYVY-fields"),
)
BY_ID = {fmt.id: fmt for fmt in FORMATS}


@dataclass(frozen=True)
class Thumb:
    format: Format
    filename: str
    offset: int


@dataclass(frozen=True)
class Photo:
    id: int
    timestamp: int
    original_size: int
    thumbs: tuple[Thumb, ...]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def collect_sources(inputs: list[str]) -> list[Path]:
    result = []
    seen = set()
    for name in inputs:
        path = Path(name)
        if path.is_dir():
            paths = sorted(
                (p for p in path.rglob("*")
                 if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS),
                key=lambda p: str(p).casefold(),
            )
            require(bool(paths), f"No supported images in {path}")
        else:
            require(path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS,
                    f"Not a supported image: {path}")
            paths = [path]
        for p in paths:
            key = p.resolve()
            if key not in seen:
                result.append(p)
                seen.add(key)
    return result


def canvas(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Aspect-preserving canvas, black bars, no crop or stretching."""
    resized = ImageOps.contain(image, size, Image.Resampling.LANCZOS)
    output = Image.new("RGB", size, (0, 0, 0))
    output.paste(resized, ((size[0] - resized.width) // 2, (size[1] - resized.height) // 2))
    return output


def qvga_photo(path: Path) -> Image.Image:
    # First frame for animated inputs, honour EXIF, flatten transparency on black.
    with Image.open(path) as original:
        image = ImageOps.exif_transpose(original).convert("RGBA")
        background = Image.new("RGBA", image.size, (0, 0, 0, 255))
        background.alpha_composite(image)
        return canvas(background.convert("RGB"), QVGA)


def test_patterns() -> list[Image.Image]:
    """Original diagnostic patterns; useful without any source photographs."""
    bars = Image.new("RGB", QVGA)
    d = ImageDraw.Draw(bars)
    for i, colour in enumerate(("white", "yellow", "cyan", "green", "magenta", "red", "blue", "black")):
        d.rectangle((i * 40, 0, i * 40 + 39, 179), fill=colour)
    for i in range(8):
        v = round(i * 255 / 7)
        d.rectangle((i * 40, 180, i * 40 + 39, 207), fill=(v, v, v))
    d.text((8, 217), "TV-OUT | QVGA | RGB + LUMA", fill="white")

    grid = Image.new("RGB", QVGA, (30, 30, 30))
    d = ImageDraw.Draw(grid)
    for x in range(0, 320, 20):
        d.line((x, 0, x, 239), fill=(100, 100, 100))
    for y in range(0, 240, 20):
        d.line((0, y, 319, y), fill=(100, 100, 100))
    d.rectangle((1, 1, 318, 238), outline="white", width=2)
    d.ellipse((100, 60, 220, 180), outline="yellow", width=2)
    d.line((160, 0, 160, 239), fill="magenta")
    d.line((0, 120, 319, 120), fill="cyan")
    d.text((7, 7), "TOP LEFT", fill="white")
    d.text((229, 218), "BOTTOM RIGHT", fill="white")

    fields = Image.new("RGB", QVGA)
    d = ImageDraw.Draw(fields)
    for y in range(240):
        d.line((0, y, 159, y), fill="white" if y % 2 == 0 else "black")
    for x in range(160, 320):
        d.line((x, 0, x, 239), fill="white" if x % 2 == 0 else "black")
    d.rectangle((0, 208, 319, 239), fill="black")
    d.text((8, 216), "HORIZONTAL / VERTICAL 1px", fill="white")
    return [bars, grid, fields]


def rgb565(image: Image.Image) -> bytes:
    data = iter(image.tobytes())
    pixels = array("H", (((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
                         for r, g, b in zip(data, data, data)))
    if sys.byteorder != "little":
        pixels.byteswap()
    return pixels.tobytes()


def uyvy_fields(image: Image.Image) -> bytes:
    """BT.601 limited-range UYVY, even scanlines followed by odd scanlines.

    Format 1019 stores two separate fields, not sequential progressive rows.
    Adjacent pixels share chrominance; average each pair before quantisation.
    """
    width, height = image.size
    require(width % 2 == 0 and height % 2 == 0, "UYVY needs even dimensions")
    src = image.tobytes()
    out = bytearray(width * height * 2)
    dst = 0
    stride = width * 3

    def luma(r: int, g: int, b: int) -> int:
        return (66*r + 129*g + 25*b + 128) // 256 + 16

    for parity in (0, 1):
        for y in range(parity, height, 2):
            for x in range(y * stride, (y + 1) * stride, 6):
                r0, g0, b0, r1, g1, b1 = src[x:x+6]
                # Studio-range BT.601; both pixels share a chroma sample.
                r, g, b = (r0+r1+1)//2, (g0+g1+1)//2, (b0+b1+1)//2
                u = (-38*r - 74*g + 112*b + 128) // 256 + 128
                v = (112*r - 94*g - 18*b + 128) // 256 + 128
                out[dst:dst+4] = bytes((u, luma(r0,g0,b0), v, luma(r1,g1,b1)))
                dst += 4
    return bytes(out)


def frame(qvga: Image.Image, fmt: Format) -> bytes:
    image = qvga if qvga.size == (fmt.width, fmt.height) else canvas(qvga, (fmt.width, fmt.height))
    result = rgb565(image) if fmt.encoding == "RGB565-LE" else uyvy_fields(image)
    require(len(result) == fmt.size, f"Unexpected size in format {fmt.id}")
    return result


class Containers:
    def __init__(self, path: Path, limit: int = MAX_CONTAINER):
        self.path = path
        self.limit = limit
        self.positions: dict[int, tuple[int, int]] = {}

    def add(self, fmt: Format, data: bytes) -> Thumb:
        index, offset = self.positions.get(fmt.id, (1, 0))
        if offset and offset + len(data) > self.limit:
            index, offset = index + 1, 0
        filename = f"F{fmt.id}_{index}.ithmb"
        with (self.path / filename).open("ab") as f:
            f.write(data)
        self.positions[fmt.id] = (index, offset + len(data))
        return Thumb(fmt, filename, offset)


# PhotoDB: the file is a tree of padded little-endian records. The three
# list records use a count, not a total length, at offset 8.
def record(tag: bytes, hlen: int, body: bytes = b"", *, fields=(), count: int | None = None) -> bytes:
    h = bytearray(hlen)
    h[:4] = tag
    struct.pack_into("<II", h, 4, hlen, hlen + len(body) if count is None else count)
    for offset, fmt, value in fields:
        struct.pack_into("<" + fmt, h, offset, value)
    return bytes(h) + body


def text_record(kind: int, text: str) -> bytes:
    encoded = text.encode("utf-8" if kind == 1 else "utf-16-le")
    padding = (-len(encoded)) % 4
    # String fields start after the 24-byte mhod base header.
    extra = struct.pack("<IBBHI", len(encoded), 1 if kind == 1 else 2, 0, 0, 0)
    return record(b"mhod", 24, extra + encoded + bytes(padding),
                  fields=((12, "H", kind), (15, "B", padding)))


def thumb_record(thumb: Thumb) -> bytes:
    f = thumb.format
    name = text_record(3, f":Thumbs:{thumb.filename}")
    # Black borders are already baked into the entire frame; no cropping/padding
    # offsets in mhni. Height and width describe the complete stored rectangle.
    mhni = record(b"mhni", 0x4C, name, fields=(
        (12, "I", 1), (16, "I", f.id), (20, "I", thumb.offset),
        (24, "I", f.size), (32, "H", f.height), (34, "H", f.width),
    ))
    return record(b"mhod", 24, mhni, fields=((12, "H", 2),))


def photo_record(photo: Photo) -> bytes:
    return record(b"mhii", 0x98, b"".join(thumb_record(t) for t in photo.thumbs), fields=(
        (12, "I", len(photo.thumbs)), (16, "I", photo.id),
        (20, "Q", photo.id + 2), (40, "I", photo.timestamp),
        (44, "I", photo.timestamp), (48, "I", photo.original_size),
    ))


def album_record(name: str, ids: list[int], album_id: int, previous: int, master: bool) -> bytes:
    members = b"".join(record(b"mhia", 40, fields=((16, "I", i),)) for i in ids)
    # Use the Video-era layout mirrored by libgpod on 64-bit hosts. The
    # optional music ID is zero, and this album only references its photo IDs.
    return record(b"mhba", 0x94, text_record(1, name) + members, fields=(
        (12, "I", 1), (16, "I", len(ids)), (20, "I", album_id),
        (30, "B", 1 if master else 2), (36, "I", 5), (64, "I", previous),
    ))


def photo_database(photos: list[Photo], album: str) -> bytes:
    ids = [p.id for p in photos]
    aid = 0x64 + len(photos)
    albums = [album_record("Photo Library", ids, aid, 0x64, True)]
    if album and album.casefold() != "photo library":
        albums.append(album_record(album, ids, aid + 1, 0x65, False))
    files = [record(b"mhif", 0x7C, fields=((16, "I", fmt.id), (20, "I", fmt.size)))
             for fmt in FORMATS]
    sections = (
        record(b"mhli", 0x5C, b"".join(photo_record(p) for p in photos), count=len(photos)),
        record(b"mhla", 0x5C, b"".join(albums), count=len(albums)),
        record(b"mhlf", 0x5C, b"".join(files), count=len(files)),
    )
    body = b"".join(record(b"mhsd", 0x60, section, fields=((12, "H", i),))
                    for i, section in enumerate(sections, 1))
    return record(b"mhfd", 0x84, body, fields=(
        (16, "I", 2), (20, "I", 3), (28, "I", aid + len(albums)), (48, "B", 2),
    ))


def build_stage(root: Path, sources: list[Path], patterns: bool, album: str,
                *, container_limit: int = MAX_CONTAINER) -> dict:
    require(bool(sources) or patterns, "Provide photos or --test-pattern")
    require(len(sources) + (3 if patterns else 0) <= 10000, "Limit: 10000 photos")
    require(len(album.encode("utf-8")) <= 255 and "\0" not in album, "Invalid album name")
    root.mkdir(parents=True, exist_ok=False)
    try:
        thumbs = root / "Photos" / "Thumbs"
        thumbs.mkdir(parents=True)
        containers = Containers(thumbs, container_limit)
        photos = []

        def add(image: Image.Image, original_size: int, unix: float) -> None:
            timestamp = min(0xFFFFFFFF, max(0, int(unix) + MAC_EPOCH))
            references = tuple(containers.add(fmt, frame(image, fmt)) for fmt in FORMATS)
            photos.append(Photo(0x40 + len(photos), timestamp, min(original_size, 0xFFFFFFFF), references))

        if patterns:
            for image in test_patterns():
                add(image, 320*240*3, time.time())
        for path in sources:
            stat = path.stat()
            add(qvga_photo(path), stat.st_size, stat.st_mtime)
        (root / PHOTO_DB).write_bytes(photo_database(photos, album))
        return verify_stage(root)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


def verify_stage(root: Path) -> dict:
    """Independent structural checks of the DB and every referenced byte range."""
    data = (root / PHOTO_DB).read_bytes()

    def u32(at: int) -> int:
        return struct.unpack_from("<I", data, at)[0]

    def u16(at: int) -> int:
        return struct.unpack_from("<H", data, at)[0]

    def get(at: int, limit: int, tag: bytes, hlen: int, *, list_record=False):
        require(at + hlen <= limit and data[at:at+4] == tag and u32(at+4) == hlen,
                f"Bad {tag!r} header at {at:#x}")
        end = limit if list_record else at + u32(at+8)
        require(at+hlen <= end <= limit, f"Bad {tag!r} length at {at:#x}")
        return at+hlen, end

    def string(at: int, limit: int, kind: int) -> tuple[str, int]:
        pos, end = get(at, limit, b"mhod", 24)
        require(u16(at+12) == kind and pos+12 <= end, "Invalid mhod string")
        length = u32(pos)
        padding = data[at+15]
        encoding = data[pos+4]
        require(padding == (-length) % 4 and pos+12+length+padding == end,
                "Invalid string length")
        require(encoding == (1 if kind == 1 else 2), "Invalid string encoding")
        require(not padding or data[end-padding:end] == bytes(padding), "Nonzero string padding")
        return data[pos+12:pos+12+length].decode("utf-8" if kind == 1 else "utf-16-le"), end

    cursor, end = get(0, len(data), b"mhfd", 0x84)
    require(end == len(data) and u32(16) == 2 and u32(20) == 3, "Invalid Photo Database root")
    ranges: dict[str, list[tuple[int,int]]] = {}
    photo_ids = []
    albums = []
    file_formats = set()

    for index, tag in enumerate((b"mhli", b"mhla", b"mhlf"), 1):
        section, section_end = get(cursor, end, b"mhsd", 0x60)
        require(u16(cursor+12) == index, "Invalid section index")
        pos, _ = get(section, section_end, tag, 0x5C, list_record=True)
        count = u32(section+8)
        require(count <= (section_end-pos)//12, "Invalid record count")
        for _ in range(count):
            if index == 1:
                child, photo_end = get(pos, section_end, b"mhii", 0x98)
                require(u32(pos+12) == len(FORMATS), "Unexpected photo format count")
                photo_ids.append(u32(pos+16))
                seen = set()
                for _ in FORMATS:
                    thumb, thumb_end = get(child, photo_end, b"mhod", 24)
                    require(u16(child+12) == 2, "Invalid thumbnail container")
                    name_pos, name_end = get(thumb, thumb_end, b"mhni", 0x4C)
                    fmt_id, offset, size = struct.unpack_from("<III", data, thumb+16)
                    require(fmt_id in BY_ID and fmt_id not in seen, "Unexpected format ID")
                    seen.add(fmt_id)
                    fmt = BY_ID[fmt_id]
                    require(u32(thumb+12) == 1 and size == fmt.size and
                            u16(thumb+28) == u16(thumb+30) == 0 and
                            (u16(thumb+34), u16(thumb+32)) == (fmt.width, fmt.height),
                            "Invalid thumbnail geometry")
                    name, after = string(name_pos, name_end, 3)
                    require(after == name_end == thumb_end and
                            re.fullmatch(rf":Thumbs:F{fmt_id}_[1-9][0-9]*\.ithmb", name) is not None,
                            "Invalid path to thumbnail")
                    ranges.setdefault(name.split(":")[-1], []).append((offset, offset+size))
                    child = thumb_end
                require(child == photo_end, "Unexpected data in photo")
                pos = photo_end
            elif index == 2:
                child, album_end = get(pos, section_end, b"mhba", 0x94)
                require(u32(pos+12) == 1, "Invalid album title count")
                title, child = string(child, album_end, 1)
                members = []
                for _ in range(u32(pos+16)):
                    _, member_end = get(child, album_end, b"mhia", 40)
                    require(member_end == child+40, "Invalid album member size")
                    members.append(u32(child+16))
                    child = member_end
                require(child == album_end and members == photo_ids, "Album has wrong members")
                require(data[pos+30] == (1 if not albums else 2), "Invalid album type")
                albums.append(title)
                pos = album_end
            else:
                _, file_end = get(pos, section_end, b"mhif", 0x7C)
                fmt_id = u32(pos+16)
                require(fmt_id in BY_ID and fmt_id not in file_formats and
                        u32(pos+20) == BY_ID[fmt_id].size and file_end == pos+0x7C,
                        "Invalid file format record")
                file_formats.add(fmt_id)
                pos = file_end
        require(pos == section_end, "Unexpected data after section")
        cursor = section_end
    require(cursor == end and photo_ids and len(photo_ids) == len(set(photo_ids)) and albums and
            file_formats == set(BY_ID), "Incomplete Photo Database")
    thumb_dir = root / "Photos" / "Thumbs"
    require(set(p.name for p in thumb_dir.iterdir()) == set(ranges), "Unexpected thumbnail files")
    total = len(data)
    for name, intervals in ranges.items():
        previous = 0
        for start, stop in sorted(intervals):
            require(start == previous and stop > start, f"Invalid offset in {name}")
            previous = stop
        require((thumb_dir / name).stat().st_size == previous, f"Length mismatch in {name}")
        total += previous
    return {
        "photos": len(photo_ids),
        "albums": albums,
        "master_resolution": "320x240",
        "formats": [{"id": f.id, "width": f.width, "height": f.height, "encoding": f.encoding}
                    for f in FORMATS],
        "thumbnail_files": len(ranges),
        "bytes": total,
    }


def boot_command(program: str, *args) -> str:
    process = subprocess.run([program, *map(str, args)], capture_output=True,
                             text=True, encoding="utf-8", errors="replace")
    if process.returncode:
        raise ValueError(f"ipod-boot {args[0]} failed: {process.stderr.strip() or process.stdout.strip()}")
    return process.stdout


def fat_tree(program: str, disk: Path) -> dict[str, tuple[str, bool]]:
    entries = {}
    for line in boot_command(program, "fat", disk, "tree").splitlines():
        # ipod-boot prints paths as /NAME followed by tab-separated metadata.
        path, sep, _ = line.partition("\tclus=")
        if not sep or not path.startswith("/"):
            continue
        is_dir = path.endswith("/")
        path = path.rstrip("/")
        entries[path.casefold()] = (path, is_dir)
    return entries


def sha256_file(path: Path) -> bytes:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.digest()


def import_image(source: Path, output: Path, sources: list[Path], patterns: bool,
                 album: str, program: str) -> dict:
    require(source.is_file(), f"Disk image not found: {source}")
    require(not output.exists() and not output.is_symlink(),
            f"Output already exists: {output}")
    require(source.resolve() != output.resolve(), "Use a different output image")
    require(output.parent.is_dir(), f"Output directory does not exist: {output.parent}")
    # No FAT replacement in ipod-boot. Refuse an existing library before doing
    # an expensive copy. Empty Photos and Thumbs directories are fine.
    for name, (_, is_dir) in fat_tree(program, source).items():
        if not is_dir and (name == "/photos" or name.startswith("/photos/")):
            raise ValueError("Source contains an existing Photos library. Use a fresh image; "
                             "ipod-boot cannot replace files.")
    require(shutil.disk_usage(output.parent).free >= source.stat().st_size,
            "Not enough space to copy the disk image")
    with tempfile.TemporaryDirectory(prefix=".ipod-photos-", dir=output.parent) as temp:
        temp = Path(temp)
        staging = temp / "stage"
        result = build_stage(staging, sources, patterns, album)
        require(shutil.disk_usage(output.parent).free >= source.stat().st_size,
                "Not enough space for the staged library and disk copy")
        working = temp / "disk.img"
        # Input has to be offline. Never open it for writing.
        shutil.copyfile(source, working)
        boot_command(program, "put-files", working, staging)
        # Read back every inserted file from the FAT volume and compare its hash.
        entries = fat_tree(program, working)
        for file in sorted(staging.rglob("*")):
            if not file.is_file():
                continue
            key = "/" + file.relative_to(staging).as_posix().casefold()
            require(key in entries and not entries[key][1], f"Missing from destination: {key}")
            extracted = temp / "readback"
            boot_command(program, "fat", working, "cat", entries[key][0], extracted)
            require(sha256_file(extracted) == sha256_file(file), f"Read-back mismatch: {key}")
            extracted.unlink()
        # On Windows rename refuses an existing destination; on POSIX use a
        # hardlink for exclusive publication. Temporary files share its volume.
        require(not output.exists() and not output.is_symlink(), f"Output already exists: {output}")
        if os.name == "nt":
            working.rename(output)
        else:
            os.link(working, output)
        result["image"] = str(output.resolve())
        result["readback_verified"] = True
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def inputs(p):
        p.add_argument("photos", nargs="*", help="Image files or directories (recursive)")
        p.add_argument("--test-pattern", action="store_true", help="Add three generated QVGA test patterns")
        p.add_argument("--album", default="TV-out test", help="Optional second album name")

    stage = sub.add_parser("stage", help="Create a new folder for ipod-boot put-files")
    stage.add_argument("output", type=Path)
    inputs(stage)
    imp = sub.add_parser("import", help="Create a new disk image and install the photos")
    imp.add_argument("disk", type=Path, help="Offline FAT32 iPod disk image")
    imp.add_argument("output", type=Path, help="New image; must not exist")
    inputs(imp)
    imp.add_argument("--ipod-boot", default="ipod-boot", help="Path to ipod-boot executable")
    verify = sub.add_parser("verify", help="Check a generated staging folder")
    verify.add_argument("folder", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "verify":
            report = verify_stage(args.folder)
        else:
            photos = collect_sources(args.photos)
            if args.command == "stage":
                report = build_stage(args.output, photos, args.test_pattern, args.album)
                report["stage"] = str(args.output.resolve())
            else:
                report = import_image(args.disk, args.output, photos, args.test_pattern,
                                      args.album, args.ipod_boot)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    except (OSError, ValueError, struct.error) as error:
        print(f"ipod_photos: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
