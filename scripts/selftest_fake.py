#!/usr/bin/env python3
"""
Fake GitHub backend and shared fixtures for selftest.py.
"""

import io
import json
import plistlib
import struct
import sys
import zipfile
import zlib
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import altstore_lib as lib  # noqa: E402

from release import GitHubRelease as _RealGitHubRelease  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class FakeReleaseFactory:
    def __init__(self, fake):
        self.fake = fake

    def __call__(self, token):
        client = _RealGitHubRelease(token)
        client.api = self.fake.sync_api
        return client


def make_ipa(bundle_id, version="0.5.1", name="Nuvio", build="133",
             with_dir_entry=True, category=None, entitlements=None,
             privacy=None):
    info = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleDisplayName": name,
        "CFBundleShortVersionString": version,
        "CFBundleVersion": build,
        "CFBundleExecutable": "App",
        "MinimumOSVersion": "16.1",
    }
    if category:
        info["LSApplicationCategoryType"] = category
    info.update(privacy or {})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if with_dir_entry:
            zf.writestr("Payload/App.app/", "")
        zf.writestr(
            "Payload/App.app/Info.plist",
            plistlib.dumps(info, fmt=plistlib.FMT_BINARY),
        )
        zf.writestr(
            "Payload/App.app/App",
            macho_with_entitlements(entitlements) if entitlements
            else b"x" * 5000,
        )
    return buf.getvalue()


def macho_with_entitlements(entitlements: dict) -> bytes:
    """A minimal 64-bit Mach-O whose code signature carries entitlements.

    Apple's layout: a mach_header_64, one LC_CODE_SIGNATURE, then the
    signature SuperBlob holding a single entitlements blob (an XML plist).
    """
    ent_xml = plistlib.dumps(entitlements, fmt=plistlib.FMT_XML)
    ent_blob = struct.pack(">II", 0xFADE7171, 8 + len(ent_xml)) + ent_xml
    superblob = (
        struct.pack(">III", 0xFADE0CC0, 12 + 8 + len(ent_blob), 1)
        + struct.pack(">II", 5, 20)
        + ent_blob
    )
    header = struct.pack(
        "<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 1,
        16, 0, 0,
    )
    command = struct.pack("<IIII", 0x1D, 16, len(header) + 16, len(superblob))
    return header + command + superblob


def png_chunk(ctype: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + ctype + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))


def png_chunks(data: bytes) -> dict:
    out: dict[bytes, bytes] = {}
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        out[ctype] = data[pos + 8:pos + 8 + length]
        pos += 12 + length
    return out


def crushed_icon_png() -> bytes:
    width, height, bit_depth = 4, 2, 4
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, 3, 0, 0, 0)
    co = zlib.compressobj(9, zlib.DEFLATED, -15)  # raw deflate, as CgBI has
    idat = co.compress(bytes([0x00, 0x12, 0x34, 0x00, 0x56, 0x78]))
    return (PNG_MAGIC + png_chunk(b"CgBI", b"")
            + png_chunk(b"IHDR", ihdr)
            + png_chunk(b"PLTE", bytes([1, 2, 3, 4, 5, 6]))
            + png_chunk(b"IDAT", idat + co.flush())
            + png_chunk(b"IEND", b""))


def plain_png() -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    return (PNG_MAGIC + png_chunk(b"IHDR", ihdr)
            + png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\x00"))
            + png_chunk(b"IEND", b""))


def make_ipa_with_icon(bundle_id="com.test.icon", version="1.0") -> bytes:
    info = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleDisplayName": "Icon",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": "1",
        "CFBundleIcons": {
            "CFBundlePrimaryIcon": {"CFBundleIconFiles": ["AppIcon60x60"]}
        },
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Payload/App.app/", "")
        zf.writestr(
            "Payload/App.app/Info.plist",
            plistlib.dumps(info, fmt=plistlib.FMT_BINARY),
        )
        zf.writestr("Payload/App.app/AppIcon60x60@2x.png", crushed_icon_png())
        zf.writestr("Payload/App.app/binary", b"x" * 1000)
    return buf.getvalue()


class FakeGitHub:
    def __init__(self):
        self.repos = {}
        self.commits = {}
        self.assets = {}
        self.download_store = {}
        self.downloads = []
        self.fail_downloads = {}
        self.live_assets = set()
        self.tag_fetches = 0
        self.next_id = 100

    def add_repo(self, repo, desc, owner, releases):
        self.repos[repo] = {"desc": desc, "owner": owner, "releases": releases}

    def set_commit(self, repo, tag, sha):
        self.commits.setdefault(repo, {})[tag] = sha

    def add_download(self, url, data):
        self.download_store[url] = data

    def seed_asset(self, name, size):
        self.next_id += 1
        self.assets[name] = {
            "id": self.next_id, "name": name, "size": size,
            "updated_at": "2026-09-24T11:45:57Z",
            "browser_download_url": (
                "https://github.com/starkayc/iOS/releases/"
                f"download/ipa-assets/{name}"
            ),
        }

    def api(self, url, token=None):
        if "/releases/tags/" in url:
            repo, tag = url.split("/repos/", 1)[1].split(
                "/releases/tags/", 1
            )
            tag = unquote(tag)
            if repo == f"{lib.GITHUB_USER}/{lib.GITHUB_REPO}":
                self.tag_fetches += 1
                return {
                    "id": 1,
                    "assets": [
                        dict(a) for a in self.assets.values()
                    ],
                }
            if repo in self.repos:
                for r in self.repos[repo]["releases"]:
                    if r["tag_name"] == tag:
                        return r
            raise lib.GitHubError(
                f"HTTP 404 Not Found for {url}", status=404
            )
        if "/releases?per_page=100" in url:
            repo = url.split("/repos/", 1)[1].split("/releases", 1)[0]
            if repo not in self.repos:
                raise lib.GitHubError(
                    f"HTTP 404 Not Found for {url}", status=404
                )
            releases = self.repos[repo]["releases"]
            page = int(url.split("&page=", 1)[1]) if "&page=" in url else 1
            return releases[(page - 1) * 100:page * 100]
        if "/commits/" in url:
            repo = url.split("/repos/", 1)[1].split("/commits/", 1)[0]
            tag = unquote(url.rsplit("/commits/", 1)[1])
            return {"sha": self.commits[repo][tag]}
        if "/repos/" in url:
            repo = url.split("/repos/", 1)[1]
            if repo in self.repos:
                r = self.repos[repo]
                return {"description": r["desc"], "owner": {"login": r["owner"]}}
        raise AssertionError(f"unexpected API call: {url}")

    def download(self, url, dest, token=None, expected_size=None):
        if url in self.fail_downloads:
            raise RuntimeError(self.fail_downloads[url])
        data = self.download_store.get(url)
        if data is None:
            raise AssertionError(f"unexpected download: {url}")
        dest.write_bytes(data)
        self.downloads.append((url, dest.name))

    def sync_api(self, url, data=None, method=None,
                 content_type="application/octet-stream"):
        if method == "DELETE":
            asset_id = int(url.rstrip("/").rsplit("/", 1)[1])
            self.assets = {
                k: v for k, v in self.assets.items() if v["id"] != asset_id
            }
            return None
        if "uploads.github.com" in url and data is not None:
            name = unquote(url.split("name=", 1)[1])
            stored = lib.github_asset_name(name)
            self.assets.pop(stored, None)
            self.next_id += 1
            payload = data.read() if hasattr(data, "read") else data
            self.assets[stored] = {
                "id": self.next_id, "name": stored, "size": len(payload),
                "updated_at": "2026-09-24T12:00:00Z",
            }
            return {"id": self.next_id, "name": stored, "state": "uploaded"}
        if "/releases" in url and data is not None:
            return {"id": 1}
        if "/releases/tags/" in url:
            self.tag_fetches += 1
            return {
                "id": 1,
                "assets": [dict(a) for a in self.assets.values()],
            }
        raise AssertionError(f"unexpected sync call: {method} {url}")

SHA_KSIGN = "03a3a9c1234567890123456789012345678901234"
SHA_KSIGN_NEW = "0abc123456789012345678901234567890123456"


def release(tag, prerelease, *assets, body=""):
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "published_at": "2026-09-23T06:37:37Z",
        "body": body,
        "assets": [
            {"name": n, "size": s, "browser_download_url": u}
            for n, s, u in assets
        ],
    }


def build_fixture(tmp: Path, feather_tag="v2.9.0", ksign_sha=SHA_KSIGN):
    sources = tmp / "sources.json"
    sources.write_text(json.dumps({"sources": [
        {"name": "Feather", "repo": "claration/Feather", "release_type": "stable"},
        {"name": "Ksign", "repo": "Nyasami/Ksign", "release_type": "prerelease"},
        {"name": "Nuvio Enhanced", "repo": "luqmanfadlli/NuvioMobile-iOS",
         "release_type": "stable",
         "bundle_id_override": "com.nuvio.enhancedmedia",
         "display_name": "Nuvio Enhanced"},
        {"name": "Ferrite", "repo": "Ferrite-iOS/Ferrite", "release_type": "stable"},
    ]}, indent=2), encoding="utf-8")

    fake = FakeGitHub()
    fake.add_repo("claration/Feather", "Feather desc", "claration", [
        release(feather_tag, False, ("Feather.ipa", 1000, "https://up/feather")),
    ])
    fake.add_repo("Nyasami/Ksign", "Ksign desc", "Nyasami", [
        release("beta", True, ("Ksign.ipa", 1000, "https://up/ksign")),
    ])
    fake.set_commit("Nyasami/Ksign", "beta", ksign_sha)
    fake.add_repo("luqmanfadlli/NuvioMobile-iOS", "Enhanced desc", "luqmanfadlli", [
        release("0.5.1-beta", False,
                ("Nuvio-0.5.1-Enhanced.ipa", 1000, "https://up/enhanced")),
    ])
    fake.add_repo("Ferrite-iOS/Ferrite", "Ferrite desc", "Ferrite-iOS", [
        release("v0.7.4", False,
                ("Ferrite-iOS_v0.7.4.ipa.zip", 1000, "https://up/ferrite.zip")),
    ])

    fake.add_download("https://up/feather",
                      make_ipa("thewonderofyou.Feather", "2.9.0", "Feather"))
    fake.add_download("https://up/ksign",
                      make_ipa("nya.asami.ksign", "1.6.1", "Ksign"))
    fake.add_download("https://up/enhanced",
                      make_ipa("com.nuvio.media", "0.5.1", "Nuvio"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "Ferrite-iOS_v0.7.4.ipa",
            make_ipa("me.kingbri.Ferrite", "0.7.4", "Ferrite", "26"),
        )
    fake.add_download("https://up/ferrite.zip", buf.getvalue())
    fake.add_download("https://up/balatro",
                      make_ipa("com.example.balatro", "1.0", "Balatro"))

    lib.SOURCES_JSON = sources
    lib.IPAS_DIR = tmp / "ipas"
    lib.ICONS_DIR = tmp / "icons"
    lib.REPO_JSON = tmp / "repo.json"
    lib.CURRENT_RELEASES_JSON = tmp / "current_releases.json"
    lib.github_api = fake.api
    lib.download_file = fake.download
    lib.live_asset_names = lambda: fake.live_assets
    return fake


def seed_current_releases(tmp: Path, feather="2.9.0",
                          ksign="03a3a9c", ferrite="0.7.4"):
    data = {
        "Feather": {"release_type": "stable", "version": feather},
        "Ksign": {"release_type": "prerelease", "commit": ksign},
        "Nuvio Enhanced": {"release_type": "stable", "version": "0.5.1-beta"},
        "Ferrite": {"release_type": "stable", "version": ferrite},
    }
    path = tmp / "current_releases.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def seed_repo_json(tmp: Path, apps: list[dict]):
    path = tmp / "repo.json"
    path.write_text(json.dumps({"apps": apps}, indent=2), encoding="utf-8")


def app_entry(bundle_id, name, url):
    return {
        "name": name,
        "bundleIdentifier": bundle_id,
        "developerName": "dev",
        "iconURL": "",
        "localizedDescription": "",
        "subtitle": "",
        "tintColor": "3c94fc",
        "category": "utilities",
        "versions": [{
            "downloadURL": url,
            "size": 1000,
            "version": "1.0",
            "buildVersion": "1",
            "date": "2026-07-14T20:15:52Z",
            "localizedDescription": "",
            "minOSVersion": "16.0",
        }],
        "appPermissions": {},
        "version": "1.0",
        "versionDate": "2026-07-14T20:15:52Z",
        "size": 1000,
        "downloadURL": url,
    }


def asset_url(filename):
    return ("https://github.com/starkayc/iOS/releases/"
            f"download/ipa-assets/{filename}")


def seed_up_to_date(fake, tmp, feather="2.9.0", ksign="03a3a9c",
                    ferrite="0.7.4", missing=()):
    seed_current_releases(tmp, feather=feather, ksign=ksign, ferrite=ferrite)
    published = {
        "Ksign": ("nya.asami.ksign", f"Ksign.pre-{ksign}.ipa"),
        "Nuvio Enhanced": (
            "com.nuvio.enhancedmedia", "Nuvio-Enhanced.rel-0.5.1.ipa",
        ),
        "Feather": ("thewonderofyou.Feather", f"Feather.rel-{feather}.ipa"),
        "Ferrite": ("me.kingbri.Ferrite", f"Ferrite.rel-{ferrite}.ipa"),
    }
    apps = []
    for name, (bundle_id, filename) in published.items():
        if name not in missing:
            fake.seed_asset(filename, 1000)
        apps.append(app_entry(bundle_id, name, asset_url(filename)))
    seed_repo_json(tmp, apps)
