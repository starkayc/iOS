#!/usr/bin/env python3
"""
Everything that opens an IPA (a zip archive with Payload/*.app/ inside).
"""

import os
import plistlib
import struct
import zipfile
import zlib
from pathlib import Path
from typing import Optional

import cli_common as diag

from altstore_lib import safe_stem


def ipa_problem(path: Path) -> str:
    if not path.exists():
        return "file is missing"
    with open(path, "rb") as f:
        head = f.read(16)
    if head[:4] != b"PK\x03\x04":
        return (f"not a zip archive: starts with {head[:8].hex(' ')} "
                f"({head[:8]!r})")
    try:
        with zipfile.ZipFile(path) as zf:
            app_dir = find_app_bundle(zf)
            if app_dir is None:
                return "zip has no Payload/*.app bundle — not an IPA"
            if extract_info_plist(zf, app_dir) is None:
                return "app bundle has no readable Info.plist"
            bad = zf.testzip()
            if bad:
                return f"corrupt entry in zip: {bad}"
    except zipfile.BadZipFile as ex:
        return f"broken zip (truncated or damaged): {ex}"
    except Exception as ex:
        # testzip() lets zlib.error, NotImplementedError (compression
        # method) and RuntimeError (encrypted entry) through.  Whatever a
        # bad upload raises, it must fail that app and not the whole run.
        return f"unreadable: {type(ex).__name__}: {ex}"
    return ""


def find_app_bundle(zf: zipfile.ZipFile) -> Optional[str]:
    """Return the first .app/ directory inside Payload/.

    Standard IPAs have an explicit "Payload/Name.app/" directory entry,
    but some re-zipped IPAs omit directory entries entirely.  Fall back
    to inferring the app dir from its files' paths.
    """
    for name in zf.namelist():
        if name.startswith("Payload/") and name.endswith(".app/"):
            parts = name[len("Payload/"):].rstrip("/").split("/")
            if len(parts) == 1:
                return name

    app_dirs = set()
    for name in zf.namelist():
        if not name.startswith("Payload/"):
            continue
        head, sep, _ = name[len("Payload/"):].partition("/")
        if sep and head.endswith(".app"):
            app_dirs.add(f"Payload/{head}/")
    return sorted(app_dirs)[0] if app_dirs else None


def extract_info_plist(zf: zipfile.ZipFile, app_dir: str) -> Optional[dict]:
    plist_path = app_dir + "Info.plist"
    if plist_path not in zf.namelist():
        return None
    try:
        with zf.open(plist_path) as f:
            return plistlib.load(f)
    except Exception:
        return None


def find_icon_files(info: dict, zf: zipfile.ZipFile, app_dir: str) -> list[str]:
    candidates: set[str] = set()

    bundle_icons = info.get("CFBundleIcons", {})
    primary = bundle_icons.get("CFBundlePrimaryIcon", {})
    for name in primary.get("CFBundleIconFiles", []):
        candidates.add(name)

    for name in info.get("CFBundleIconFiles", []):
        candidates.add(name)

    singular = info.get("CFBundleIconFile")
    if singular:
        candidates.add(singular)

    all_files = {n for n in zf.namelist() if n.startswith(app_dir)}

    found: list[tuple[int, str]] = []

    for icon_name in candidates:
        base = os.path.splitext(icon_name)[0]
        for full_path in all_files:
            fname = os.path.basename(full_path)
            fbase = os.path.splitext(fname)[0]
            if fbase == icon_name or fbase == base or fbase.startswith(base):
                if full_path.lower().endswith((".png", ".jpg", ".jpeg")):
                    info_entry = zf.getinfo(full_path)
                    found.append((info_entry.file_size, full_path))

    if not found:
        for full_path in all_files:
            fname = os.path.basename(full_path).lower()
            if not full_path.lower().endswith((".png", ".jpg", ".jpeg")):
                continue
            if any(
                keyword in fname
                for keyword in ("appicon", "icon", "app_icon")
            ):
                info_entry = zf.getinfo(full_path)
                found.append((info_entry.file_size, full_path))

    found.sort(key=lambda x: x[0])
    return [p for _, p in found]


_OMITTED_ENTITLEMENTS = {
    "application-identifier",
    "com.apple.developer.team-identifier",
}

# Mach-O / code-signing constants (Apple's loader.h and cs_blobs.h).
_MH_MAGIC = (0xFEEDFACE, 0xFEEDFACF)
_FAT_MAGIC = (0xCAFEBABE, 0xCAFEBABF)
_LC_CODE_SIGNATURE = 0x1D
_CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
_CSMAGIC_EMBEDDED_ENTITLEMENTS = 0xFADE7171
_CSSLOT_ENTITLEMENTS = 5


def _read_entitlements(reader, size: int) -> dict:
    """The entitlements plist out of a Mach-O's code signature.

    ``reader(offset, length)`` returns bytes from the binary.  {} means
    unsigned, or signed with the DER-encoded entitlements modern iOS also
    allows, which this does not decode.
    """
    head = reader(0, min(size, 65536))
    if len(head) < 8:
        return {}
    magic_be = struct.unpack(">I", head[:4])[0]
    slices: list[tuple[int, int]] = []
    if magic_be in _FAT_MAGIC:
        entry = 32 if magic_be == _FAT_MAGIC[1] else 20
        for i in range(struct.unpack(">I", head[4:8])[0]):
            base = 8 + i * entry
            chunk = head[base:base + entry]
            if len(chunk) < entry:
                break
            slices.append(struct.unpack(">II", chunk[8:16]))
    else:
        slices.append((0, size))

    for offset, length in slices:
        found = _slice_entitlements(reader, offset, length)
        if found:
            return found
    return {}


def _slice_entitlements(reader, base: int, length: int) -> dict:
    head = reader(base, min(length, 65536))
    if len(head) < 28:
        return {}
    magic = struct.unpack("<I", head[:4])[0]
    if magic not in _MH_MAGIC:
        return {}
    header_size = 32 if magic == _MH_MAGIC[1] else 28
    sizeofcmds = struct.unpack("<I", head[20:24])[0]
    commands = reader(base + header_size, min(sizeofcmds, 1 << 20))

    pos = 0
    while pos + 8 <= len(commands):
        cmd, cmdsize = struct.unpack("<II", commands[pos:pos + 8])
        if cmdsize < 8:
            break
        if cmd == _LC_CODE_SIGNATURE and pos + 16 <= len(commands):
            dataoff, datasize = struct.unpack(
                "<II", commands[pos + 8:pos + 16]
            )
            return _signature_entitlements(reader, base + dataoff, datasize)
        pos += cmdsize
    return {}


def _signature_entitlements(reader, offset: int, size: int) -> dict:
    blob = reader(offset, min(size, 4 << 20))
    if len(blob) < 12:
        return {}
    magic, _length, count = struct.unpack(">III", blob[:12])
    if magic != _CSMAGIC_EMBEDDED_SIGNATURE:
        return {}
    for i in range(count):
        entry = blob[12 + i * 8:20 + i * 8]
        if len(entry) < 8:
            break
        slot, start = struct.unpack(">II", entry)
        if slot != _CSSLOT_ENTITLEMENTS:
            continue
        head = blob[start:start + 8]
        if len(head) < 8:
            continue
        blob_magic, blob_length = struct.unpack(">II", head)
        if blob_magic != _CSMAGIC_EMBEDDED_ENTITLEMENTS:
            continue
        try:
            parsed = plistlib.loads(blob[start + 8:start + blob_length])
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _profile_entitlements(zf: zipfile.ZipFile, app_dir: str) -> dict:
    """Entitlements from the bundle's embedded provisioning profile.

    A re-signed build always carries one, so it stands in for a binary
    whose signature blob this cannot read.
    """
    path = app_dir + "embedded.mobileprovision"
    if path not in zf.namelist():
        return {}
    blob = zf.read(path)
    start = blob.find(b"<?xml")
    end = blob.find(b"</plist>", start)
    if start < 0 or end < 0:
        return {}
    try:
        profile = plistlib.loads(blob[start:end + len(b"</plist>")])
    except Exception:
        return {}
    entitlements = profile.get("Entitlements") if profile else None
    return entitlements if isinstance(entitlements, dict) else {}


def _bundle_dirs(zf: zipfile.ZipFile, app_dir: str) -> list[str]:
    dirs = [app_dir]
    for name in zf.namelist():
        if not name.startswith(app_dir):
            continue
        rest = name[len(app_dir):]
        parts = rest.split("/")
        if len(parts) >= 3 and parts[0] in ("PlugIns", "Extensions"):
            nested = app_dir + parts[0] + "/" + parts[1] + "/"
            if nested not in dirs:
                dirs.append(nested)
    return dirs


def extract_permissions(zf: zipfile.ZipFile, app_dir: str) -> dict:
    """The appPermissions object for an IPA: entitlements and privacy keys.

    AltStore refuses an install when this disagrees with the IPA it
    downloads.
    """
    entitlements: set[str] = set()
    privacy: dict[str, str] = {}

    for bundle in _bundle_dirs(zf, app_dir):
        info = extract_info_plist(zf, bundle) or {}
        for key, value in info.items():
            if key.endswith("UsageDescription") and isinstance(value, str):
                privacy[key] = value

        executable = bundle + str(info.get("CFBundleExecutable", ""))
        signed: dict = {}
        if executable in zf.namelist():
            entry = zf.getinfo(executable)

            def read(offset: int, length: int, path: str = executable):
                with zf.open(path) as f:
                    f.seek(offset)
                    return f.read(length)

            signed = _read_entitlements(read, entry.file_size)
        for key in signed or _profile_entitlements(zf, bundle):
            if key not in _OMITTED_ENTITLEMENTS:
                entitlements.add(key)

    return {
        "entitlements": sorted(entitlements),
        "privacy": privacy,
    }


def extract_metadata(ipa_path: Path) -> Optional[dict]:
    """Open an IPA and extract all relevant metadata.

    Returns a dict with keys:
        bundleIdentifier, name, version, buildVersion, minOSVersion,
        category (the raw LSApplicationCategoryType, "" when absent),
        permissions (entitlements + privacy keys AltStore checks),
        icon_paths (list of paths inside the IPA, largest last),
    or None if the IPA couldn't be parsed.
    """
    try:
        with zipfile.ZipFile(ipa_path, "r") as zf:
            app_dir = find_app_bundle(zf)
            if not app_dir:
                diag.warn("No .app bundle found in Payload/")
                return None

            info = extract_info_plist(zf, app_dir)
            if not info:
                diag.warn("No readable Info.plist found")
                return None

            bundle_id = info.get("CFBundleIdentifier", "unknown")
            name = (
                info.get("CFBundleDisplayName")
                or info.get("CFBundleName")
                or bundle_id
            )
            version = info.get("CFBundleShortVersionString", "1.0")
            build = info.get("CFBundleVersion", "1")
            min_os = info.get("MinimumOSVersion", "12.0")

            icon_paths = find_icon_files(info, zf, app_dir)

            return {
                "bundleIdentifier": bundle_id,
                "name": name,
                "version": version,
                "buildVersion": build,
                "minOSVersion": min_os,
                "category": info.get("LSApplicationCategoryType", ""),
                "permissions": extract_permissions(zf, app_dir),
                "icon_paths": icon_paths,
            }
    except (zipfile.BadZipFile, KeyError, plistlib.InvalidFileException) as e:
        diag.error(f"Failed to read IPA: {e}")
        return None


def patch_bundle_id(ipa_path: Path, new_bundle_id: str) -> bool:
    """Rewrite CFBundleIdentifier in the IPA's Info.plist.

    AltStore re-signs apps on install, so a second bundle ID lets two
    builds of the same app coexist in one source (e.g. "Nuvio" and
    "Nuvio Enhanced").  The plist keeps its original format and the zip is
    rebuilt in place.
    """
    with zipfile.ZipFile(ipa_path, "r") as zf:
        app_dir = find_app_bundle(zf)
        if not app_dir:
            diag.warn(f"Cannot patch bundle ID — no .app bundle in {ipa_path.name}")
            return False
        plist_path = app_dir + "Info.plist"
        if plist_path not in zf.namelist():
            diag.warn(f"Cannot patch bundle ID — no Info.plist in {ipa_path.name}")
            return False
        raw = zf.read(plist_path)

    info = plistlib.loads(raw)
    if info.get("CFBundleIdentifier") == new_bundle_id:
        print(f"    ✓ bundle ID already {new_bundle_id}")
        return True

    info["CFBundleIdentifier"] = new_bundle_id
    is_binary = raw.startswith(b"bplist00")
    new_raw = plistlib.dumps(
        info, fmt=plistlib.FMT_BINARY if is_binary else plistlib.FMT_XML
    )

    # The new archive goes to a temp file first, because Windows can't
    # replace a file that still has a handle open.
    tmp_path = ipa_path.with_suffix(".ipa.patched")
    with zipfile.ZipFile(ipa_path, "r") as zin, zipfile.ZipFile(
        tmp_path, "w"
    ) as zout:
        for item in zin.infolist():
            if item.filename == plist_path:
                zout.writestr(
                    item, new_raw, compress_type=zipfile.ZIP_DEFLATED
                )
            else:
                zout.writestr(
                    item, zin.read(item.filename), compress_type=item.compress_type
                )
    tmp_path.replace(ipa_path)
    print(f"    ↯ bundle ID → {new_bundle_id}")
    return True


def _uncrush_png(data: bytes) -> bytes:
    """Convert an Apple crushed PNG (CgBI) to a standard PNG.

    iOS apps often ship "crushed" PNGs that have their red and blue colour
    channels swapped and use raw deflate instead of zlib-wrapped deflate.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return data

    chunks: list[tuple[bytes, bytes]] = []
    pos = 8
    while pos < len(data):
        if pos + 12 > len(data):
            break
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        chunks.append((ctype, cdata))
        pos += 12 + length

    if not chunks or chunks[0][0] != b"CgBI":
        return data

    ihdr = None
    for ctype, cdata in chunks:
        if ctype == b"IHDR":
            ihdr = cdata
            break
    if not ihdr:
        return data

    width = struct.unpack(">I", ihdr[0:4])[0]
    height = struct.unpack(">I", ihdr[4:8])[0]
    bit_depth = ihdr[8]
    color_type = ihdr[9]

    samples_per_pixel = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type, 1)
    bits_per_pixel = samples_per_pixel * bit_depth
    bpp = max(1, (bits_per_pixel + 7) // 8)

    idat_data = b"".join(
        cdata for ctype, cdata in chunks if ctype == b"IDAT"
    )
    try:
        raw = zlib.decompress(idat_data, -15)  # raw deflate
    except zlib.error:
        return data

    # For an indexed or grey image under 8 bits deep, the row length is
    # not width * bpp.
    stride = (width * bits_per_pixel + 7) // 8 + 1
    prev_row: Optional[bytearray] = None
    rows: list[bytearray] = []

    for row_idx in range(height):
        start = row_idx * stride
        if start + stride > len(raw):
            break
        filt = raw[start]
        row = bytearray(raw[start + 1 : start + stride])

        if filt == 1:  # Sub
            for i in range(bpp, len(row)):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif filt == 2 and prev_row:  # Up
            for i in range(len(row)):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif filt == 3:  # Average
            for i in range(len(row)):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i] if prev_row else 0
                row[i] = (row[i] + (left + up) // 2) & 0xFF
        elif filt == 4:  # Paeth
            for i in range(len(row)):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i] if prev_row else 0
                up_left = prev_row[i - bpp] if prev_row and i >= bpp else 0
                p = left + up - up_left
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
                pr = left if pa <= pb and pa <= pc else up if pb <= pc else up_left
                row[i] = (row[i] + pr) & 0xFF

        if color_type in (2, 6) and bit_depth == 8:
            for p in range(0, len(row) - bpp + 1, bpp):
                row[p], row[p + 2] = row[p + 2], row[p]

        rows.append(row)
        prev_row = row

    if color_type == 3:
        for ctype, cdata in chunks:
            if ctype == b"PLTE":
                plt = bytearray(cdata)
                for i in range(0, len(plt) - 2, 3):
                    plt[i], plt[i + 2] = plt[i + 2], plt[i]
                chunks = [
                    (b"PLTE", bytes(plt)) if t == b"PLTE" else (t, d)
                    for t, d in chunks
                ]
                break

    re_encoded = b"".join(b"\x00" + bytes(r) for r in rows)
    new_idat = zlib.compress(re_encoded)

    def _write_chunk(buf: bytearray, ctype: bytes, cdata: bytes) -> None:
        buf.extend(struct.pack(">I", len(cdata)))
        buf.extend(ctype)
        buf.extend(cdata)
        crc = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
        buf.extend(struct.pack(">I", crc))

    out = bytearray(b"\x89PNG\r\n\x1a\n")
    for ctype, cdata in chunks:
        if ctype in (b"CgBI", b"iDOT", b"IDAT", b"IEND"):
            continue
        _write_chunk(out, ctype, cdata)
    _write_chunk(out, b"IDAT", new_idat)
    _write_chunk(out, b"IEND", b"")

    return bytes(out)


_PNG_METADATA = (b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME")


def strip_png_metadata(data: bytes) -> bytes:
    """Drop text, EXIF and timestamp chunks; the pixels stay untouched.

    Editors store author names, paths and dates in them, and the icons are
    published.  Anything that does not parse as a PNG is returned as is.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return data
    out = bytearray(data[:8])
    pos = 8
    while pos + 12 <= len(data):
        end = pos + 12 + struct.unpack(">I", data[pos:pos + 4])[0]
        if end > len(data):
            return data
        ctype = data[pos + 4:pos + 8]
        if ctype not in _PNG_METADATA:
            out += data[pos:end]
        pos = end
        if ctype == b"IEND":
            return bytes(out)
    return data


def extract_icon(
    ipa_path: Path,
    icon_paths: list[str],
    bundle_id: str,
    icons_dir: Path,
) -> Optional[str]:
    if not icon_paths:
        print("    No icon candidates found")
        return None

    best = icon_paths[-1]
    ext = os.path.splitext(best)[1] or ".png"
    output_name = f"{safe_stem(bundle_id)}{ext}"
    output_path = icons_dir / output_name

    try:
        with zipfile.ZipFile(ipa_path, "r") as zf:
            raw = zf.read(best)

        uncrushed = _uncrush_png(raw)
        output_path.write_bytes(strip_png_metadata(uncrushed))

        size_kb = output_path.stat().st_size // 1024
        tag = " (uncrushed)" if uncrushed != raw else ""
        print(f"    ✓ Icon extracted → icons/{output_name} ({size_kb} KB){tag}")
        return output_name
    except Exception as e:
        diag.error(f"Failed to extract icon: {e}")
        return None
