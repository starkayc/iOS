#!/usr/bin/env python3
"""End-to-end selftest: run from the repo root with `python scripts/selftest.py`."""

import io
import http.client
import json
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import altstore_lib as lib  # noqa: E402
import cli_common as cli  # noqa: E402
import ipa  # noqa: E402
import release as rel  # noqa: E402
import sync_release as sr  # noqa: E402
from add_custom_ipa import run_custom_upload  # noqa: E402
from check_releases import run_check  # noqa: E402
from generate_repo import generate_repo  # noqa: E402
from generate_repo import short_subtitle  # noqa: E402
from update_source import (  # noqa: E402
    _changelog,
    update_source,
    update_source_report,
)
from selftest_fake import (  # noqa: E402
    FakeGitHub,
    FakeReleaseFactory,
    SHA_KSIGN_NEW,
    app_entry,
    asset_url,
    build_fixture,
    crushed_icon_png,
    make_ipa,
    make_ipa_with_icon,
    plain_png,
    png_chunk,
    png_chunks,
    release,
    seed_current_releases,
    seed_repo_json,
    seed_up_to_date,
)

cli.setup_stdio()

_RealGithubApi = lib.github_api
_RealDownloadFile = lib.download_file
_RealLiveAssetNames = lib.live_asset_names
_RealGitHubRelease = rel.GitHubRelease


PASS = 0


def check(cond, msg):
    global PASS
    if cond:
        PASS += 1
        print(f"  ✓ {msg}")
    else:
        print(f"  ✗ FAIL: {msg}")
        raise AssertionError(msg)


def test_naming():
    print("\n── naming helpers ──")
    check(lib.sanitize_version("0.5.1-beta") == "0.5.1", "sanitize beta suffix")
    check(lib.sanitize_version("2.0.0-rc.2") == "2.0.0", "sanitize rc suffix")
    check(lib.sanitize_version("1.15.11_3.7.1") == "1.15.11_3.7.1",
          "sanitize leaves underscore version alone")
    check(lib.sanitize_version("release-1.4.1") == "1.4.1",
          "sanitize drops a leading release prefix")
    check(lib.ipa_filename("qBitControl", version="release-1.4.1")
          == "qBitControl.rel-1.4.1.ipa",
          "release prefix not baked into the file name")
    check(lib.ipa_filename("Nuvio Enhanced", version="0.5.1-beta")
          == "Nuvio-Enhanced.rel-0.5.1.ipa", "stable filename (dot form)")
    check(lib.ipa_filename("Ksign", commit="03a3a9c1234")
          == "Ksign.pre-03a3a9c.ipa", "prerelease filename (dot form)")
    check(lib.sanitize_version("nightly-20261104") == "20261104",
          "sanitize drops a leading nightly prefix")
    check(lib.ipa_filename("ARMSX2", version="nightly-20261104",
                           release_type="nightly")
          == "ARMSX2.nig-20261104.ipa", "nightly filename (dot form)")
    check(lib.parse_ipa_filename("ARMSX2.nig-20261104.ipa")
          == ("ARMSX2", "nig", "20261104"), "parse nightly filename")
    check(lib.parse_ipa_filename("Nuvio-Enhanced.rel-0.5.1.ipa")
          == ("Nuvio-Enhanced", "rel", "0.5.1"), "parse stable filename")
    check(lib.parse_ipa_filename("Ksign.pre-03a3a9c.ipa")
          == ("Ksign", "pre", "03a3a9c"), "parse prerelease filename")
    check(lib.parse_ipa_filename("My App.ipa") == ("My App", "", ""),
          "parse plain filename")
    check(lib.github_asset_name("Feather(rel-2.9.0).ipa")
          == "Feather.rel-2.9.0.ipa", "github sanitization: parens → dot")
    check(lib.github_asset_name("Nuvio Enhanced.ipa")
          == "Nuvio.Enhanced.ipa", "github sanitization: space → dot")
    check(lib.github_asset_name("Feather.rel-2.9.0.ipa")
          == "Feather.rel-2.9.0.ipa", "github sanitization: safe name unchanged")
    check(lib.canonical_filename("App(1).ipa") == "App.1.ipa",
          "canonical_filename matches GitHub's stored asset name")
    check(lib.canonical_filename("My App.ipa") == "My-App.ipa",
          "a space becomes a dash, not a dot")
    check(lib.safe_stem("com.example.app") == "com.example.app",
          "safe_stem leaves a normal bundle ID alone")
    check(lib.safe_stem("../../escape") == "_.._escape",
          "safe_stem drops separators and leading dots")
    check(lib.safe_stem("") == "app", "safe_stem never returns an empty name")
    check(lib.ipa_filename("App", version="1.0/../x") == "App.rel-1.0_.._x.ipa",
          "a hostile version cannot escape ipas/")
    check(lib.version_from_tag("v2.9.0") == "2.9.0",
          "version_from_tag strips a real v prefix")
    check(lib.version_from_tag("version-2.0") == "version-2.0",
          "a tag that merely starts with 'v' keeps its name")
    check(lib.version_from_tag("2026.1005.0-lazer") == "2026.1005.0-lazer",
          "a tag without a v prefix is untouched")


def test_ipa_without_dir_entries():
    print("\n── IPAs without zip directory entries ──")
    tmp = Path(tempfile.mkdtemp())
    ipa_path = tmp / "NoDirs.ipa"
    ipa_path.write_bytes(make_ipa("com.test.nodirs", with_dir_entry=False))
    meta = ipa.extract_metadata(ipa_path)
    check(meta is not None, "metadata extracted without a directory entry")
    check(meta and meta["bundleIdentifier"] == "com.test.nodirs",
          "bundle ID correct")
    check(ipa.patch_bundle_id(ipa_path, "com.test.nodirs.patched"),
          "bundle-ID patch works on dir-entry-less IPAs")
    check(ipa.extract_metadata(ipa_path)["bundleIdentifier"]
          == "com.test.nodirs.patched", "patched bundle ID readable")


def test_crushed_icon_png():
    print("\n── crushed (CgBI) icons: rebuild, find, extract ──")
    chunks = png_chunks(ipa._uncrush_png(crushed_icon_png()))
    check(b"CgBI" not in chunks and b"IHDR" in chunks and b"IDAT" in chunks,
          "the CgBI chunk is gone and the image chunks are rebuilt")
    check(zlib.decompress(chunks[b"IDAT"]) == b"\x00\x12\x34\x00\x56\x78",
          "both sub-byte rows survive the round trip")
    check(chunks[b"PLTE"] == bytes([3, 2, 1, 6, 5, 4]),
          "the indexed palette's red and blue are swapped")
    plain = plain_png()
    check(ipa._uncrush_png(plain) == plain, "a normal PNG is returned as-is")

    tmp = Path(tempfile.mkdtemp())
    ipa_path = tmp / "Icon.ipa"
    ipa_path.write_bytes(make_ipa_with_icon())
    meta = ipa.extract_metadata(ipa_path)
    check(meta["icon_paths"] == ["Payload/App.app/AppIcon60x60@2x.png"],
          "find_icon_files resolves the plist's icon name to the real file")

    icons_dir = tmp / "icons"
    icons_dir.mkdir()
    name = ipa.extract_icon(
        ipa_path, meta["icon_paths"], meta["bundleIdentifier"], icons_dir
    )
    check(name == "com.test.icon.png", "icon saved under the bundle ID")
    saved = (icons_dir / name).read_bytes()
    check(saved[:8] == b"\x89PNG\r\n\x1a\n" and b"CgBI" not in saved,
          "the published icon is an uncrushed PNG")

    escaped = ipa.extract_icon(
        ipa_path, meta["icon_paths"], "../../escape", icons_dir
    )
    check(
        escaped is not None
        and "/" not in escaped
        and (icons_dir / escaped).exists()
        and not (tmp / "escape.png").exists(),
        f"a traversing bundle ID stays inside icons/ (got {escaped})",
    )


def test_png_metadata_is_stripped():
    print("\n── strip_png_metadata: published icons carry no metadata ──")
    clean = plain_png()
    iend = clean.rindex(b"IEND") - 4
    tagged = (clean[:iend] + png_chunk(b"tEXt", b"Author\x00Someone")
              + png_chunk(b"eXIf", b"MM") + png_chunk(b"tIME", b"\x00" * 7)
              + clean[iend:])
    check(ipa.strip_png_metadata(tagged) == clean, "only metadata is dropped")
    check(ipa.strip_png_metadata(tagged[:-6]) == tagged[:-6],
          "a truncated PNG is left alone")
    check(ipa.strip_png_metadata(b"\xff\xd8jpg") == b"\xff\xd8jpg",
          "a non-PNG is left alone")


def test_custom_upload_never_prints_the_link():
    print("\n── add_custom_ipa: the link's secrets stay out of the log ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    url = "https://files.example/a.ipa?sig=TOPSECRET"
    fake.add_download(url, make_ipa("com.test.link", "1.0", "Link"))
    rel_client, out, stdout = rel.GitHubRelease, io.StringIO(), sys.stdout
    rel.GitHubRelease = FakeReleaseFactory(fake)
    sys.stdout = out
    try:
        rc = run_custom_upload("Link", "1.0", url, token="t")
    finally:
        sys.stdout = stdout
        rel.GitHubRelease = rel_client
    check(rc == 0, "the upload worked")
    check("TOPSECRET" not in out.getvalue()
          and "files.example" in out.getvalue(), "only the host is printed")


def test_prune_stale_icons():
    print("\n── generate_repo: stale icons are pruned; dry run writes nothing ──")
    tmp = Path(tempfile.mkdtemp())
    lib.SOURCES_JSON = tmp / "sources.json"
    lib.IPAS_DIR = tmp / "ipas"
    lib.ICONS_DIR = tmp / "icons"
    lib.REPO_JSON = tmp / "repo.json"
    lib.CURRENT_RELEASES_JSON = tmp / "current_releases.json"
    lib.IPAS_DIR.mkdir()
    lib.ICONS_DIR.mkdir()

    (lib.IPAS_DIR / "App.rel-1.0.ipa").write_bytes(
        make_ipa_with_icon("com.test.prune", "1.0")
    )
    (lib.ICONS_DIR / "orphan.png").write_bytes(plain_png())
    (lib.ICONS_DIR / "placeholder.png").write_bytes(plain_png())

    check(generate_repo() is True, "repo.json built")
    check((lib.ICONS_DIR / "com.test.prune.png").exists(),
          "the icon the new entry points at is kept")
    check((lib.ICONS_DIR / "placeholder.png").exists(),
          "the placeholder fallback is kept")
    check(not (lib.ICONS_DIR / "orphan.png").exists(),
          "an icon no entry points at is removed")

    repo_before = lib.REPO_JSON.read_text(encoding="utf-8")
    (lib.ICONS_DIR / "orphan.png").write_bytes(plain_png())
    (lib.IPAS_DIR / "App.rel-1.0.ipa").write_bytes(
        make_ipa_with_icon("com.test.prune", "2.0")
    )
    check(generate_repo(dry_run=True) is True, "dry run reports a change")
    check(lib.REPO_JSON.read_text(encoding="utf-8") == repo_before,
          "a dry run does not write repo.json")
    check((lib.ICONS_DIR / "orphan.png").exists(),
          "a dry run does not delete a stale icon")


def test_check_releases():
    print("\n── check_for_updates / check_releases ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_current_releases(tmp)

    fake.seed_asset("Feather.rel-2.9.0.ipa", 1000)
    fake.seed_asset("Ksign.pre-03a3a9c.ipa", 1000)
    fake.seed_asset("Nuvio-Enhanced.rel-0.5.1.ipa", 1000)
    fake.seed_asset("Ferrite.rel-0.7.4.ipa", 1000)

    report = lib.check_for_updates()
    by_name = {e["name"]: e for e in report["entries"]}
    check(not report["any_changed"], "no changes detected when all current")
    check(by_name["Feather"]["asset_in_release"], "Feather asset present")
    check(by_name["Ksign"]["expected_filename"] == "Ksign.pre-03a3a9c.ipa",
          "Ksign tracked by commit")
    check(by_name["Nuvio Enhanced"]["expected_filename"]
          == "Nuvio-Enhanced.rel-0.5.1.ipa", "Enhanced filename sanitized")

    before = (tmp / "current_releases.json").read_text(encoding="utf-8")
    check(run_check() == 0, "run_check exits 0 when unchanged")
    check((tmp / "current_releases.json").read_text(encoding="utf-8") == before,
          "current_releases.json untouched when unchanged")

    fake.repos["claration/Feather"]["releases"].insert(0, release(
        "v2.10.0", False, ("Feather.ipa", 1000, "https://up/feather")))
    fake.set_commit("Nyasami/Ksign", "beta", SHA_KSIGN_NEW)

    report = lib.check_for_updates()
    by_name = {e["name"]: e for e in report["entries"]}
    check(report["any_changed"], "changes detected after bumps")
    check(by_name["Feather"]["changed"]
          and by_name["Feather"]["latest"] == "2.10.0", "Feather bump detected")
    check(by_name["Ksign"]["changed"]
          and by_name["Ksign"]["latest"] == "0abc123", "Ksign sha move detected")
    check(by_name["Nuvio Enhanced"]["changed"] is False,
          "Enhanced unchanged")

    check(run_check() == 0, "run_check exits 0 after changes")
    written = json.loads((tmp / "current_releases.json").read_text(encoding="utf-8"))
    check(written["Feather"]["version"] == "2.10.0"
          and written["Ksign"]["commit"] == "0abc123",
          "current_releases.json updated")


def test_update_source_unchanged():
    print("\n── update_source (nothing to do) ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_current_releases(tmp)
    fake.seed_asset("Feather.rel-2.9.0.ipa", 1000)
    fake.seed_asset("Ksign.pre-03a3a9c.ipa", 1000)
    fake.seed_asset("Nuvio-Enhanced.rel-0.5.1.ipa", 1000)
    fake.seed_asset("Ferrite.rel-0.7.4.ipa", 1000)

    seed_repo_json(tmp, [
        app_entry("thewonderofyou.Feather", "Feather",
                  asset_url("Feather.rel-2.9.0.ipa")),
        app_entry("nya.asami.ksign", "Ksign",
                  asset_url("Ksign.pre-03a3a9c.ipa")),
        app_entry("com.nuvio.enhancedmedia", "Nuvio Enhanced",
                  asset_url("Nuvio-Enhanced.rel-0.5.1.ipa")),
        app_entry("me.kingbri.Ferrite", "Ferrite",
                  asset_url("Ferrite.rel-0.7.4.ipa")),
    ])
    repo_before = lib.REPO_JSON.read_text(encoding="utf-8")

    check(update_source() is False, "update_source returns False (clean exit)")
    check(fake.downloads == [], "nothing was downloaded")
    check(lib.REPO_JSON.read_text(encoding="utf-8") == repo_before,
          "repo.json untouched")


def test_update_source_bump_and_recovery():
    print("\n── update_source (bump + recovery + override + zip) ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_current_releases(tmp, feather="2.8.0")
    fake.repos["claration/Feather"]["releases"].insert(0, release(
        "v2.10.0", False, ("Feather.ipa", 1000, "https://up/feather")))

    fake.seed_asset("Ksign.pre-03a3a9c.ipa", 1000)
    fake.seed_asset("Nuvio Enhanced.ipa", 999)
    fake.seed_asset("Feather.rel-2.8.0.ipa", 1000)

    seed_repo_json(tmp, [
        app_entry("nya.asami.ksign", "Ksign",
                  asset_url("Ksign.pre-03a3a9c.ipa")),
        app_entry("thewonderofyou.Feather", "Feather",
                  asset_url("Feather.ipa")),
        app_entry("com.nuvio.enhancedmedia", "Nuvio Enhanced",
                  asset_url("Nuvio%20Enhanced.ipa")),
        app_entry("me.kingbri.Ferrite", "Ferrite",
                  asset_url("Ferrite.ipa")),
    ])

    check(update_source() is True, "update_source did work")

    downloaded = {name for _, name in fake.downloads}
    check(downloaded == {
        "Feather.rel-2.10.0.ipa",
        "Nuvio-Enhanced.rel-0.5.1.ipa",
        "Ferrite.rel-0.7.4.ipa.zip",
    }, f"only changed/missing apps downloaded (got {sorted(downloaded)})")

    enhanced_meta = ipa.extract_metadata(
        lib.IPAS_DIR / "Nuvio-Enhanced.rel-0.5.1.ipa")
    check(enhanced_meta["bundleIdentifier"] == "com.nuvio.enhancedmedia",
          "bundle-ID override applied after download")

    recorded = lib.load_current_releases()
    check(recorded["Feather"]["version"] == "2.10.0",
          "current_releases.json records the new Feather version")

    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    apps = {a["bundleIdentifier"]: a for a in repo["apps"]}
    check(apps["thewonderofyou.Feather"]["downloadURL"]
          .endswith("Feather.rel-2.10.0.ipa"), "Feather URL versioned")
    check(apps["com.nuvio.enhancedmedia"]["name"] == "Nuvio Enhanced",
          "Enhanced app named via display_name")
    check(apps["com.nuvio.enhancedmedia"]["downloadURL"]
          .endswith("Nuvio-Enhanced.rel-0.5.1.ipa"),
          "Enhanced URL dashed + versioned")
    check(apps["me.kingbri.Ferrite"]["downloadURL"]
          .endswith("Ferrite.rel-0.7.4.ipa"), "Ferrite came through the zip fallback")
    check("nya.asami.ksign" in apps,
          "Ksign preserved as an external app (not re-downloaded)")
    return fake


def test_check_releases_all_fail():
    print("\n── check_releases: every app unreadable is a failure ──")
    tmp = Path(tempfile.mkdtemp())
    build_fixture(tmp)
    seed_current_releases(tmp)

    def boom(url, token=None):
        raise RuntimeError("API is down")

    lib.github_api = boom
    check(run_check() == 1, "run_check exits 1 when no app could be checked")
    worked, failures = update_source_report()
    check(worked is False, "update_source did no work")
    check(sorted(failures)
          == ["Feather", "Ferrite", "Ksign", "Nuvio Enhanced",
              "ipa-assets release"],
          f"every unreadable app is a failure ({failures})")


def test_channel_with_nothing_publishable_is_not_a_failure():
    print("\n── update_source: a channel with no IPA yet is skipped, not failed ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    lib.SOURCES_JSON.write_text(json.dumps({"sources": [
        {"name": "Dolphin", "repo": "OatmealDome/dolphin-ios",
         "release_type": "stable"},
    ]}, indent=2), encoding="utf-8")
    fake.add_repo("OatmealDome/dolphin-ios", "a GameCube emulator",
                  "OatmealDome", [
        release("v5.0.0b6", True,
                ("Non-Jailbroken.ipa", 1000, "https://up/nope")),
    ])

    worked, failures = update_source_report()
    check(failures == [],
          f"a stable channel with only prereleases is not a failure "
          f"(got {failures})")
    check(worked is False, "and it publishes nothing")


def _seed_gone_repo_fixture(tmp):
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp)
    lib.SOURCES_JSON.write_text(json.dumps({"sources": [
        {"name": "Feather", "repo": "claration/Feather",
         "release_type": "stable"},
        {"name": "Ksign", "repo": "Nyasami/Ksign",
         "release_type": "prerelease"},
        {"name": "Nuvio Enhanced", "repo": "luqmanfadlli/NuvioMobile-iOS",
         "release_type": "stable"},
        {"name": "Ferrite", "repo": "Ferrite-iOS/Ferrite",
         "release_type": "stable"},
        {"name": "Mangayomi", "repo": "kodjodevf/mangayomi",
         "release_type": "stable"},
    ]}, indent=2), encoding="utf-8")
    return fake


def test_removed_repo_is_skipped_not_failed():
    print("\n── update_source: a removed repo is skipped, not a failure ──")
    tmp = Path(tempfile.mkdtemp())
    _seed_gone_repo_fixture(tmp)

    report = lib.check_for_updates()
    check(report["gone"] == ["Mangayomi"],
          f"the removed repo is reported as gone (got {report['gone']})")

    worked, failures = update_source_report()
    check(failures == [],
          f"a removed repo does not fail the run (got {failures})")
    check(worked is False, "and it publishes nothing")


def test_gone_repo_does_not_block_stale_asset_cleanup():
    print("\n── update_source: a removed repo does not disable deletion ──")
    tmp = Path(tempfile.mkdtemp())
    fake = _seed_gone_repo_fixture(tmp)
    fake.assets["Feather.rel-2.8.0.ipa"] = {
        "id": 99, "name": "Feather.rel-2.8.0.ipa", "size": 10,
        "browser_download_url": "https://up/stale",
    }

    _worked, failures = update_source_report()
    check(failures == [],
          f"the run is clean, so the pipeline may delete (got {failures})")

    rc = sr.sync_release("test", no_delete=bool(failures),
                         client=FakeReleaseFactory(fake)("test"))
    check(rc == 0, "sync_release exited 0")
    check("Feather.rel-2.8.0.ipa" not in fake.assets,
          "the unreferenced asset was pruned while a repo was gone")


def test_transient_error_still_fails_the_run():
    print("\n── update_source: a rate limit is still a failure ──")
    tmp = Path(tempfile.mkdtemp())
    build_fixture(tmp)
    seed_current_releases(tmp)

    def limited(url, token=None):
        raise lib.GitHubError(
            "HTTP 403 rate limit exceeded for " + url, status=403
        )

    lib.github_api = limited
    report = lib.check_for_updates()
    check(report["gone"] == [],
          f"a rate limit is not reported as gone (got {report['gone']})")
    _worked, failures = update_source_report()
    check(sorted(failures) == ["Feather", "Ferrite", "Ksign",
                               "Nuvio Enhanced", "ipa-assets release"],
          f"a rate limit still fails every unreadable app ({failures})")


def test_release_pages_walk_past_page_one():
    print("\n── latest_release_info: an IPA beyond page one is found ──")
    releases = [
        release(f"nightly-2026{i:04d}", True,
                ("build.zip", 1000, "https://up/x"))
        for i in range(100)
    ]
    releases.append(
        release("v1.0.0", False, ("App.ipa", 1000, "https://up/app"))
    )
    fake = FakeGitHub()
    fake.add_repo("a/b", "desc", "a", releases)
    lib.github_api = fake.api

    info = lib.latest_release_info("a/b", "stable")
    check(info is not None and info["tag"] == "v1.0.0",
          f"page two is read when page one has no IPA (got {info})")


def test_add_custom_ipa(fake: FakeGitHub):
    print("\n── add_custom_ipa (download + validate + generate + sync) ──")
    rel.GitHubRelease = FakeReleaseFactory(fake)

    rc = run_custom_upload("Balatro", "1.0", "https://up/balatro",
                           description="A card game", subtitle="",
                           token="test", developer="LocalThunk")
    check(rc == 0, "run_custom_upload exited 0")
    check((lib.IPAS_DIR / "Balatro.rel-1.0.ipa").exists(),
          "custom IPA named Balatro.rel-1.0.ipa")
    meta = lib.load_custom_meta()
    check(meta.get("Balatro.rel-1.0.ipa", {}).get("description")
          == "A card game", "sidecar records the description")

    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    apps = {a["bundleIdentifier"]: a for a in repo["apps"]}
    balatro = apps.get("com.example.balatro")
    check(balatro is not None, "Balatro added to repo.json")
    check(balatro and balatro["name"] == "Balatro",
          "display name comes from the file, not the IPA")
    check(balatro and balatro["localizedDescription"] == "A card game",
          "description from the sidecar")
    check(balatro and balatro["subtitle"] == "",
          f"a short description is not repeated as the subtitle "
          f"(got {balatro['subtitle']!r})")
    check(balatro and balatro["developerName"] == "LocalThunk",
          f"developer from the sidecar (got {balatro['developerName']!r})")
    check(balatro and balatro["downloadURL"].endswith("Balatro.rel-1.0.ipa"),
          "custom URL versioned")
    check(balatro and balatro["versions"][0].get("localizedDescription")
          == "", "no release link leaves What's New blank")
    check("Balatro.rel-1.0.ipa" in fake.assets,
          "the asset was uploaded to the release")
    check("Nuvio Enhanced.ipa" in fake.assets
          and "Feather.rel-2.8.0.ipa" in fake.assets,
          "custom upload leaves other assets alone")
    return balatro


def test_invalid_custom_ipa():
    print("\n── add_custom_ipa rejects an unreadable IPA ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    rel.GitHubRelease = FakeReleaseFactory(fake)
    fake.add_download("https://up/bad", b"this is not a zip file")
    fake.seed_asset("existing.ipa", 123)

    rc = run_custom_upload("BadApp", "1.0", "https://up/bad", token="test")
    check(rc == 1, "run_custom_upload fails on an unreadable IPA")
    check(set(fake.assets) == {"existing.ipa"},
          "nothing was uploaded for the bad IPA")
    check("BadApp" not in (lib.REPO_JSON.read_text(encoding="utf-8")
          if lib.REPO_JSON.exists() else ""),
          "repo.json has no BadApp entry")


def test_custom_upload_version_and_release_changelog():
    print("\n── add_custom_ipa: manual version + release changelog ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    rel.GitHubRelease = FakeReleaseFactory(fake)
    fake.add_repo(
        "SideloadLabs/EeveeSpotifyReincarnated",
        "Enhancing your Spotify experience on iOS",
        "SideloadLabs",
        [release("7.5.1", False,
                 body="## What's New\n* Fixed playback\n")],
    )
    fake.add_download(
        "https://up/eevee",
        make_ipa("com.spotify.client", "9.2.4", "Spotify"),
    )
    rc = run_custom_upload(
        "EeveeSpotifyReincarnated",
        "7.5.1_9.2.4",
        "https://up/eevee",
        token="test",
        release_url=(
            "https://github.com/SideloadLabs/EeveeSpotifyReincarnated/"
            "releases/tag/7.5.1"
        ),
    )
    check(rc == 0, "custom upload with a release link exited 0")
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    spotify = next(
        a for a in repo["apps"]
        if a["bundleIdentifier"] == "com.spotify.client"
    )
    check(spotify["version"] == "7.5.1"
          and spotify["versions"][0]["version"] == "7.5.1",
          f"the tweak version overrides the IPA plist "
          f"(got {spotify['version']!r})")
    check(spotify["versions"][0].get("localizedDescription")
          == "What's New\n• Fixed playback",
          f"the linked release body becomes the changelog "
          f"(got {spotify['versions'][0].get('localizedDescription')!r})")
    check(spotify["downloadURL"].endswith(
        "EeveeSpotifyReincarnated.rel-7.5.1_9.2.4.ipa"),
        "the asset name keeps the full manual version")

    rc = run_custom_upload(
        "NoLink", "1.0", "https://up/balatro", token="test"
    )
    check(rc == 0, "custom upload without a release link exited 0")
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    nolink = next(
        a for a in repo["apps"]
        if a["bundleIdentifier"] == "com.example.balatro"
    )
    check(nolink["versions"][0].get("localizedDescription") == "",
          "an empty release link leaves What's New blank")

    (lib.IPAS_DIR / "NoLink.rel-1.0.ipa").unlink(missing_ok=True)
    rc = run_custom_upload(
        "BadLink", "1.0", "https://up/balatro", token="test",
        release_url="https://github.com/not/a/release",
    )
    check(rc == 1, "a malformed release link fails the upload")


def test_sync_release(fake: FakeGitHub):
    print("\n── sync_release (real client on the fake server) ──")
    real = rel.GitHubRelease("test")
    real.api = fake.sync_api

    rc = sr.sync_release("test", client=real)
    check(rc == 0, "sync_release exited 0")

    final = set(fake.assets)
    check(final == {
        "Balatro.rel-1.0.ipa",
        "Feather.rel-2.10.0.ipa",
        "Ferrite.rel-0.7.4.ipa",
        "Ksign.pre-03a3a9c.ipa",
        "Nuvio-Enhanced.rel-0.5.1.ipa",
    }, f"release ends with exactly the expected assets (got {sorted(final)})")
    check("Nuvio Enhanced.ipa" not in final
          and "Feather.rel-2.8.0.ipa" not in final,
          "legacy and old-version assets deleted")
    check(fake.tag_fetches >= 2,
          f"client re-fetched after mutations ({fake.tag_fetches} fetches)")


def test_http_error_verbose_no_retry():
    print("\n── HTTP errors: verbose, no 4xx retry, 5xx retried ──")
    calls = {"n": 0}
    orig_urlopen = lib.urllib.request.urlopen
    orig_sleep = lib.time.sleep

    def raise_404(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError(
            req.full_url, 404, "Not Found", None,
            io.BytesIO(b'{"message":"Not Found"}'),
        )

    lib.urllib.request.urlopen = raise_404
    lib.time.sleep = lambda _s: None
    try:
        try:
            _RealGithubApi("https://api.github.com/repos/x/y")
            check(False, "404 should raise GitHubError")
        except lib.GitHubError as e:
            check(e.status == 404, "GitHubError carries the 404 status")
            check("404" in str(e) and "Not Found" in str(e),
                  "error message is verbose")
            check("message" in e.body, "GitHub's response body is captured")
        check(calls["n"] == 1, f"4xx is not retried (attempts={calls['n']})")

        calls["n"] = 0

        def raise_500(req, timeout=None):
            calls["n"] += 1
            raise urllib.error.HTTPError(
                req.full_url, 500, "Server Error", None, io.BytesIO(b"boom")
            )

        lib.urllib.request.urlopen = raise_500
        try:
            _RealGithubApi("https://api.github.com/repos/x/y")
            check(False, "500 should raise GitHubError")
        except lib.GitHubError as e:
            check(e.status == 500, "5xx surfaced as GitHubError")
        check(calls["n"] == 3, f"5xx is retried (attempts={calls['n']})")
    finally:
        lib.urllib.request.urlopen = orig_urlopen
        lib.time.sleep = orig_sleep


def test_real_release_client_api():
    print("\n── GitHubRelease.api sends the token on the real code path ──")
    seen: list[dict] = []
    orig_urlopen = lib.urllib.request.urlopen

    class Resp:
        def read(self, n=-1):
            return b'{"id": 7}'
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def spy(req, timeout=None):
        seen.append(dict(req.headers))
        return Resp()

    lib.urllib.request.urlopen = spy
    try:
        client = _RealGitHubRelease("SECRET")
        check(client.api(f"{lib.API_BASE}/repos/x/y") == {"id": 7},
              "real api() returns the parsed JSON")
        check(seen and seen[0].get("Authorization") == "Bearer SECRET",
              "real api() sends the token (see _auth in altstore_lib)")
    finally:
        lib.urllib.request.urlopen = orig_urlopen


def test_upload_streams_the_file_from_the_start():
    print("\n── uploads stream the file and rewind it on retry ──")
    orig_urlopen = lib.urllib.request.urlopen
    orig_sleep = lib.time.sleep
    sent: list = []

    class Resp:
        def read(self, n=-1):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def flaky(req, timeout=None):
        headers = {k.lower(): v for k, v in req.headers.items()}
        sent.append((req.data.read(3), headers.get("content-length")))
        if len(sent) == 1:
            raise ConnectionResetError("connection reset")
        return Resp()

    path = Path(tempfile.mkdtemp()) / "payload.ipa"
    path.write_bytes(b"PAYLOAD")
    lib.urllib.request.urlopen = flaky
    lib.time.sleep = lambda _s: None
    try:
        with open(path, "rb") as src:
            lib.request_bytes("https://uploads.github.com/x", {}, data=src)
        check(
            len(sent) == 2 and all(chunk == b"PAY" for chunk, _h in sent),
            f"a retried upload restarts at byte 0 (got {sent})",
        )
        check(
            all(h == "7" for _c, h in sent),
            f"the upload declares the file size as Content-Length (got {sent})",
        )
    finally:
        lib.urllib.request.urlopen = orig_urlopen
        lib.time.sleep = orig_sleep


def test_redirects_never_carry_the_token_off_github():
    print("\n── redirects: the token is dropped when the host changes ──")
    handler = lib._SafeRedirect()

    def headers_after(url: str) -> dict:
        req = urllib.request.Request(
            "https://api.github.com/repos/x/y",
            headers={"Authorization": "Bearer SECRET"},
        )
        new_req = handler.redirect_request(req, None, 302, "Found", {}, url)
        return dict(new_req.headers)

    check(
        headers_after("https://github.com/o/r/releases/download/t/a.ipa")
        .get("Authorization") == "Bearer SECRET",
        "a redirect that stays on GitHub keeps the token",
    )
    check(
        "Authorization" not in headers_after("https://evil.example/x.ipa"),
        "a redirect to a foreign host drops the token",
    )


def test_same_version_rebuild():
    print("\n── generate_repo: same-version rebuild is detected ──")
    tmp = Path(tempfile.mkdtemp())
    lib.SOURCES_JSON = tmp / "sources.json"
    lib.IPAS_DIR = tmp / "ipas"
    lib.ICONS_DIR = tmp / "icons"
    lib.REPO_JSON = tmp / "repo.json"
    lib.CURRENT_RELEASES_JSON = tmp / "current_releases.json"
    lib.IPAS_DIR.mkdir()

    ipa = lib.IPAS_DIR / "App.rel-1.0.ipa"
    ipa.write_bytes(make_ipa("com.test.rebuild", "1.0", "App", build="1"))
    check(generate_repo() is True, "initial repo.json built")
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    apps = {a["bundleIdentifier"]: a for a in repo["apps"]}
    check(apps["com.test.rebuild"]["versions"][0]["buildVersion"] == "1",
          "build 1 recorded")
    before = lib.REPO_JSON.read_text(encoding="utf-8")

    ipa.write_bytes(make_ipa("com.test.rebuild", "1.0", "App", build="2"))
    check(generate_repo() is True, "same-version rebuild detected")
    check(lib.REPO_JSON.read_text(encoding="utf-8") != before,
          "repo.json rewritten")
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    apps = {a["bundleIdentifier"]: a for a in repo["apps"]}
    check(apps["com.test.rebuild"]["versions"][0]["buildVersion"] == "2",
          "new build recorded")

    check(generate_repo() is False, "a genuinely unchanged run is a no-op")


def test_release_version_wins_only_when_it_is_newer():
    print("\n── generate_repo: a constant IPA version can't hide an update ──")
    tmp = Path(tempfile.mkdtemp())
    lib.SOURCES_JSON = tmp / "sources.json"
    lib.IPAS_DIR = tmp / "ipas"
    lib.ICONS_DIR = tmp / "icons"
    lib.REPO_JSON = tmp / "repo.json"
    lib.CURRENT_RELEASES_JSON = tmp / "current_releases.json"
    lib.IPAS_DIR.mkdir()

    (lib.IPAS_DIR / "Osu.rel-2026.1005.0-lazer.ipa").write_bytes(
        make_ipa("sh.ppy.osulazer", "1.0", "osu!", build="2026.1005.0")
    )
    (lib.IPAS_DIR / "Apollo-Reborn.rel-1.15.11_3.8.5.ipa").write_bytes(
        make_ipa("com.christianselig.Apollo", "3.8.5", "Apollo")
    )
    check(generate_repo({
        "Osu.rel-2026.1005.0-lazer.ipa": {"version": "2026.1005.0-lazer"},
        "Apollo-Reborn.rel-1.15.11_3.8.5.ipa": {"version": "1.15.11_3.8.5"},
    }) is True, "repo.json built")

    apps = {
        app["bundleIdentifier"]: app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(apps["sh.ppy.osulazer"]["version"] == "2026.1005.0-lazer"
          and apps["sh.ppy.osulazer"]["versions"][0]["version"]
          == "2026.1005.0-lazer",
          "the release version is published when the IPA's own is stale")
    check(apps["com.christianselig.Apollo"]["version"] == "3.8.5",
          "a tag older than the IPA's own version is ignored")


def test_subtitle_never_repeats_the_description():
    print("\n── generate_repo: a copied-in subtitle is dropped ──")
    tmp = Path(tempfile.mkdtemp())
    lib.SOURCES_JSON = tmp / "sources.json"
    lib.IPAS_DIR = tmp / "ipas"
    lib.ICONS_DIR = tmp / "icons"
    lib.REPO_JSON = tmp / "repo.json"
    lib.CURRENT_RELEASES_JSON = tmp / "current_releases.json"
    lib.IPAS_DIR.mkdir()

    (lib.IPAS_DIR / "App.rel-1.0.ipa").write_bytes(
        make_ipa("com.test.subtitle", "1.0", "App")
    )
    check(generate_repo() is True, "repo.json built")
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    repo["apps"][0]["localizedDescription"] = "About text"
    repo["apps"][0]["subtitle"] = "About text"
    lib.REPO_JSON.write_text(json.dumps(repo, indent=2), encoding="utf-8")

    check(generate_repo() is True, "the duplicate counts as a change")
    app = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"][0]
    check(app["subtitle"] == "", "the duplicated subtitle is dropped")
    check(app["localizedDescription"] == "About text",
          "the description itself is kept")


def test_update_source_missing_asset():
    print("\n── update_source: release without an IPA asset is not tracked ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_current_releases(tmp, feather="2.9.0")
    fake.repos["claration/Feather"]["releases"].insert(0, release(
        "v2.10.0", False, ("Feather-installer.exe", 1000, "https://up/nope")))

    fake.seed_asset("Ksign.pre-03a3a9c.ipa", 1000)
    fake.seed_asset("Nuvio-Enhanced.rel-0.5.1.ipa", 1000)
    fake.seed_asset("Ferrite.rel-0.7.4.ipa", 1000)
    fake.seed_asset("Feather.rel-2.9.0.ipa", 1000)

    seed_repo_json(tmp, [
        app_entry("thewonderofyou.Feather", "Feather",
                  asset_url("Feather.rel-2.9.0.ipa")),
        app_entry("nya.asami.ksign", "Ksign",
                  asset_url("Ksign.pre-03a3a9c.ipa")),
        app_entry("com.nuvio.enhancedmedia", "Nuvio Enhanced",
                  asset_url("Nuvio-Enhanced.rel-0.5.1.ipa")),
        app_entry("me.kingbri.Ferrite", "Ferrite",
                  asset_url("Ferrite.rel-0.7.4.ipa")),
    ])

    worked, failures = update_source_report()
    check(failures == [], f"no failure reported (got {failures})")
    check(worked is False, "nothing was downloaded")
    check(fake.downloads == [], "no asset was fetched")
    check(lib.load_current_releases()["Feather"]["version"] == "2.9.0",
          "recorded version left untouched for the next run")


def test_fetch_outcome_states():
    print("\n── fetch_ipa_from_release: one named outcome per state ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    dest = tmp / "out.ipa"
    plain = make_ipa("com.test.plain", "1.0", "Plain")

    no_asset = release(
        "v9.9.9", False, ("Plain-installer.exe", 1000, "https://up/none")
    )
    check(rel.fetch_ipa_from_release(no_asset, {}, dest)
          == rel.FetchOutcome(missing=True, problem=""),
          "a release with no IPA reports missing, not a failure")
    check(not dest.exists(), "nothing was written for the missing case")

    fake.add_download("https://up/plain", plain)
    outcome = rel.fetch_ipa_from_release(
        release("v1.0", False, ("Plain.ipa", len(plain), "https://up/plain")),
        {}, dest,
    )
    check(outcome == rel.FetchOutcome(missing=False, problem=""),
          "a usable IPA reports neither missing nor a problem")
    check(dest.read_bytes() == plain, "the plain .ipa was written as-is")
    dest.unlink()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Plain.ipa", plain)
    fake.add_download("https://up/plain-zip", buf.getvalue())
    zipped_release = release(
        "v1.0", False, ("Plain-1.0.ipa.zip", 1000, "https://up/plain-zip")
    )
    outcome = rel.fetch_ipa_from_release(zipped_release, {}, dest)
    check(outcome == rel.FetchOutcome(missing=False, problem=""),
          "a .ipa.zip asset is ingested, not reported missing")
    check(dest.read_bytes() == plain, "the IPA inside the zip was extracted")
    dest.unlink()

    junk = b"\x1f\x8b\x08\x00" + b"x" * 4096
    fake.add_download("https://up/junk", junk)
    outcome = rel.fetch_ipa_from_release(
        release("v1.0", False, ("Plain.ipa", len(junk), "https://up/junk")),
        {}, dest,
    )
    check(not outcome.missing and "Plain.ipa" in outcome.problem,
          f"a bad IPA reports a problem (got {outcome.problem!r})")
    check(not dest.exists(), "the rejected download was dropped")

    asset = rel._pick_ipa_asset(zipped_release, {})
    check(isinstance(asset, dict) and asset["name"] == "Plain-1.0.ipa.zip",
          "_pick_ipa_asset returns the asset itself, not an (asset, flag) pair")


def test_bundle_id_patch_failure_defers_the_app():
    print("\n── update_source: a failed bundle-ID patch defers the app ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, missing=("Nuvio Enhanced",))
    real_patch = ipa.patch_bundle_id
    try:
        ipa.patch_bundle_id = lambda path, new_id: False
        worked, failures = update_source_report()
        check(failures == ["Nuvio Enhanced"],
              f"the declined patch is reported (got {failures})")
        check(worked is False, "nothing was published")
        check(lib.load_current_releases()["Nuvio Enhanced"]["version"]
              == "0.5.1-beta", "recorded version was NOT advanced")
        check(not list(lib.IPAS_DIR.glob("Nuvio-Enhanced*.ipa")),
              "the unpatchable download was dropped")

        def boom(path, new_id):
            raise RuntimeError("boom")

        ipa.patch_bundle_id = boom
        worked, failures = update_source_report()
        check(failures == ["Nuvio Enhanced"],
              f"a crashing patch is reported too (got {failures})")
        check(worked is False, "nothing was published after the crash")
    finally:
        ipa.patch_bundle_id = real_patch


def test_failed_download_keeps_state():
    print("\n── update_source: failed download does not advance state ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.8.0", ferrite="0.7.3")
    fake.repos["claration/Feather"]["releases"].insert(0, release(
        "v2.10.0", False, ("Feather.ipa", 1000, "https://up/feather")))
    fake.fail_downloads["https://up/feather"] = "connection reset by peer"

    worked, failures = update_source_report()
    check("Feather" in failures, "the failed app is reported")
    check(worked is True, "the successful app still produced work")
    recorded = lib.load_current_releases()
    check(recorded["Feather"]["version"] == "2.8.0",
          "failed app's recorded version was NOT advanced")
    check(recorded["Ferrite"]["version"] == "0.7.4",
          "successful app's recorded version WAS advanced")


def test_failed_api_never_ingests_a_stale_asset():
    print("\n── update_source: an API error must not publish a stale asset ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.10.0")
    fake.seed_asset("Feather.rel-2.9.0.ipa", 1000)
    fake.add_download(asset_url("Feather.rel-2.9.0.ipa"),
                      make_ipa("thewonderofyou.Feather", "2.9.0", "Feather"))
    real_api = fake.api

    def flaky(url, token=None):
        if "claration/Feather" in url and "/releases" in url:
            raise RuntimeError("503 after retries")
        return real_api(url, token)

    lib.github_api = flaky
    worked, failures = update_source_report()
    check(fake.downloads == [],
          f"the stale asset was left alone (got {fake.downloads})")
    check(worked is False, "nothing was published")
    urls = {
        app["bundleIdentifier"]: app["downloadURL"].rsplit("/", 1)[-1]
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(urls["thewonderofyou.Feather"] == "Feather.rel-2.10.0.ipa",
          f"repo.json still points at the current build "
          f"(got {urls['thewonderofyou.Feather']})")


def test_download_file_streams_to_disk():
    print("\n── download_file streams to disk (atomic, no partial) ──")
    tmp = Path(tempfile.mkdtemp())
    dest = tmp / "payload.bin"
    payload = b"\x00\x01\x02" * ((1024 * 1024 // 3) + 1)
    orig_urlopen = lib.urllib.request.urlopen
    orig_sleep = lib.time.sleep

    class FakeResp:
        def __init__(self, data):
            self._buf = io.BytesIO(data)

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._buf.close()

    lib.urllib.request.urlopen = lambda req, timeout=None: FakeResp(payload)
    lib.time.sleep = lambda _s: None
    try:
        _RealDownloadFile("https://example.com/big", dest)
        check(dest.read_bytes() == payload, "streamed file matches payload")
        check(not (tmp / "payload.bin.part").exists(),
              ".part cleaned up on success")

        dest2 = tmp / "fail.bin"

        class FailingResp:
            def read(self, n=-1):
                raise OSError("connection reset")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        lib.urllib.request.urlopen = lambda req, timeout=None: FailingResp()
        try:
            _RealDownloadFile("https://example.com/fail", dest2)
            check(False, "a failed download should raise")
        except lib.GitHubError:
            pass
        check(not dest2.exists(), "no partial file left on failure")
        check(not (tmp / "fail.bin.part").exists(), ".part removed on failure")

        dest3 = tmp / "short.bin"
        attempts = []

        class TruncatedResp(FakeResp):
            def read(self, n=-1):
                raise http.client.IncompleteRead(b"x" * 10, 90)

        class TruncateOnce:
            def __init__(self):
                self.n = 0

            def __call__(self, req, timeout=None):
                self.n += 1
                attempts.append(self.n)
                return TruncatedResp(payload) if self.n == 1 else FakeResp(payload)

        lib.urllib.request.urlopen = TruncateOnce()
        _RealDownloadFile("https://example.com/short", dest3)
        check(len(attempts) == 2,
              f"a truncated body is retried (attempts={len(attempts)})")
        check(dest3.read_bytes() == payload, "the retry wrote the whole body")

        dest3b = tmp / "short2.bin"
        lib.urllib.request.urlopen = lambda req, timeout=None: TruncatedResp(
            payload
        )
        try:
            _RealDownloadFile("https://example.com/short2", dest3b)
            check(False, "a body that always truncates should raise")
        except lib.GitHubError as ex:
            check("IncompleteRead" in str(ex),
                  "the real exception is reported")
        check(not dest3b.exists(), "no truncated file left behind")
        check(not (tmp / "short2.bin.part").exists(),
              ".part removed for a truncated body")

        dest4 = tmp / "want.bin"
        lib.urllib.request.urlopen = lambda req, timeout=None: FakeResp(
            payload[:50]
        )
        try:
            _RealDownloadFile("https://example.com/want", dest4, None,
                              len(payload))
            check(False, "a body shorter than expected should raise")
        except lib.GitHubError as ex:
            check("short download" in str(ex),
                  "body vs expected size is reported")
        check(not dest4.exists(), "no partial file left behind")

        dest5 = tmp / "exact.bin"
        lib.urllib.request.urlopen = lambda req, timeout=None: FakeResp(payload)
        _RealDownloadFile("https://example.com/exact", dest5, None,
                          len(payload))
        check(dest5.read_bytes() == payload, "expected size honoured")
    finally:
        lib.urllib.request.urlopen = orig_urlopen
        lib.time.sleep = orig_sleep


def test_ipa_problem_detects_junk():
    print("\n── ipa_problem: junk, truncation, no bundle ──")
    tmp = Path(tempfile.mkdtemp())
    good = tmp / "good.ipa"
    good.write_bytes(make_ipa("com.example.good", "1.0", "Good"))
    check(ipa.ipa_problem(good) == "", "a real IPA passes")

    junk = tmp / "junk.ipa"
    junk.write_bytes(b"<!DOCTYPE html>\n<html>not an ipa</html>")
    check("not a zip archive" in ipa.ipa_problem(junk),
          "non-zip body is named as such")

    cut = tmp / "cut.ipa"
    raw = good.read_bytes()
    cut.write_bytes(raw[: len(raw) // 2])
    check("broken zip" in ipa.ipa_problem(cut), "truncated zip is reported")

    nobundle = tmp / "nobundle.ipa"
    with zipfile.ZipFile(nobundle, "w") as zf:
        zf.writestr("Payload.txt", "hi")
    check("no Payload/*.app" in ipa.ipa_problem(nobundle),
          "zip without an app bundle is reported")

    badplist = tmp / "badplist.ipa"
    with zipfile.ZipFile(badplist, "w") as zf:
        zf.writestr("Payload/App.app/", "")
        zf.writestr("Payload/App.app/Info.plist", b"<plist><dict><key>x")
        zf.writestr("Payload/App.app/bin", b"x" * 100)
    check("Info.plist" in ipa.ipa_problem(badplist),
          "a malformed Info.plist is reported")
    check(ipa.extract_metadata(badplist) is None,
          "a malformed Info.plist returns None instead of raising")

    noplist = tmp / "noplist.ipa"
    with zipfile.ZipFile(noplist, "w") as zf:
        zf.writestr("Payload/App.app/", "")
        zf.writestr("Payload/App.app/bin", b"x" * 100)
    check("Info.plist" in ipa.ipa_problem(noplist),
          "an app bundle without an Info.plist is reported")


def _corrupt_ipa() -> bytes:
    """An IPA whose zip directory is fine but whose binary will not inflate."""
    buf = io.BytesIO()
    member = "Payload/App.app/binary"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Payload/App.app/Info.plist",
                    b"<plist><dict><key>CFBundleIdentifier</key>"
                    b"<string>com.x</string></dict></plist>")
        zf.writestr(member, b"hello world " * 5000)
    data = bytearray(buf.getvalue())
    start = data.find(member.encode()) + len(member)
    data[start:start + 20] = b"\xff" * 20
    return bytes(data)


def test_undecodable_archives_fail_one_app():
    print("\n── update_source: archives that raise fail their app only ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.8.0", ferrite="0.7.3",
                    ksign="aaaaaaa")
    fake.download_store["https://up/feather"] = _corrupt_ipa()
    fake.download_store["https://up/ferrite.zip"] = b"<html>not a zip</html>"

    worked, failures = update_source_report()
    check(sorted(failures) == ["Feather", "Ferrite"],
          f"a bad deflate stream and a bad .ipa.zip are reported ({failures})")
    check(worked is True, "the healthy app was still published")
    check([p.name for p in lib.IPAS_DIR.iterdir()]
          == ["Ksign.pre-03a3a9c.ipa"], "neither left a file behind")


def test_unreadable_release_does_not_refetch_everything():
    print("\n── update_source: an unreadable ipa-assets release ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp)

    def flaky(url, token=None):
        if f"{lib.GITHUB_REPO}/releases/tags/" in url:
            raise lib.GitHubError("HTTP 502 for " + url, status=502)
        return fake.api(url, token)

    lib.github_api = flaky
    worked, failures = update_source_report()
    check(fake.downloads == [], f"nothing re-downloaded ({fake.downloads})")
    check(worked is False, "nothing was published")
    check(failures == ["ipa-assets release"],
          f"the run fails, so the sync step may not delete ({failures})")


def test_removed_app_stays_removed():
    print("\n── update_source: an app removed by hand is not re-adopted ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp)
    for name, bundle_id, login in (
        ("Removed.rel-1.0.ipa", "com.test.removed", lib.PIPELINE_UPLOADER),
        ("Dropped.rel-1.0.ipa", "com.test.dropped", "starkayc"),
    ):
        fake.seed_asset(name, 4096)
        fake.assets[name]["uploader"] = {"login": login}
        fake.add_download(asset_url(name), make_ipa(bundle_id, "1.0", "App"))

    _worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    ids = {a["bundleIdentifier"] for a in
           json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]}
    check("com.test.removed" not in ids, "the pipeline's own upload is ignored")
    check("com.test.dropped" in ids, "a person's upload is still a manual drop")

    check(sr.sync_release("t", client=FakeReleaseFactory(fake)("t")) == 0,
          "sync_release exited 0")
    check("Removed.rel-1.0.ipa" not in fake.assets, "its asset is cleaned up")


def test_changed_bundle_id_replaces_the_old_entry():
    print("\n── generate_repo: a new upstream bundle ID replaces the entry ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, ksign="aaaaaaa")
    fake.download_store["https://up/ksign"] = make_ipa(
        "nya.asami.renamed", "1.7", "Ksign")

    _worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    ids = {a["bundleIdentifier"] for a in
           json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]}
    check(ids == {"nya.asami.renamed", "com.nuvio.enhancedmedia",
                  "thewonderofyou.Feather", "me.kingbri.Ferrite"},
          f"the old ID is gone and the other apps are kept ({ids})")


def test_sync_keeps_assets_the_live_source_names():
    print("\n── sync_release: a stale asset outlives the live repo.json ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp)
    old = "Feather.rel-2.8.0.ipa"
    fake.seed_asset(old, 4096)

    def sync():
        return sr.sync_release("t", client=FakeReleaseFactory(fake)("t"))

    fake.live_assets = {old}
    check(sync() == 0 and old in fake.assets, "kept while Pages names it")
    fake.live_assets = None
    check(sync() == 0 and old in fake.assets, "kept while Pages is unreadable")
    fake.live_assets = {"Feather.rel-2.9.0.ipa"}
    check(sync() == 0 and old not in fake.assets, "deleted once Pages moved on")

    orig = lib.request_bytes
    try:
        body = json.dumps({"apps": [app_entry("a", "A", asset_url(old))]})
        lib.request_bytes = lambda *_a, **_k: body.encode()
        check(_RealLiveAssetNames() == {old}, "the live repo.json is parsed")
        lib.request_bytes = lambda *_a, **_k: b"<html>"
        check(_RealLiveAssetNames() is None, "a junk response reads as None")
    finally:
        lib.request_bytes = orig


def test_rate_limits_are_retried():
    print("\n── HTTP errors: a rate limit with a wait is retried ──")
    orig_urlopen, orig_sleep = lib.urllib.request.urlopen, lib.time.sleep
    waits: list[int] = []
    calls = {"n": 0}

    def attempts(code, headers):
        calls["n"] = 0
        waits.clear()

        def fail(req, timeout=None):
            calls["n"] += 1
            raise urllib.error.HTTPError(
                req.full_url, code, "Limited", headers, io.BytesIO(b"")
            )

        lib.urllib.request.urlopen = fail
        try:
            _RealGithubApi("https://api.github.com/repos/x/y")
        except lib.GitHubError as e:
            check(e.status == code, f"HTTP {code} still surfaces in the end")
        return calls["n"]

    lib.time.sleep = waits.append
    try:
        check(attempts(429, {}) == 3, "429 is retried")
        check(attempts(403, {"Retry-After": "7"}) == 3 and waits == [7, 7],
              f"403 with Retry-After waits as told ({waits})")
        check(attempts(403, {}) == 1, "a plain 403 is not retried")
        check(attempts(429, {"Retry-After": "3600"}) == 1,
              "an hour-long wait fails at once")
    finally:
        lib.urllib.request.urlopen = orig_urlopen
        lib.time.sleep = orig_sleep


def test_corrupt_upstream_ipa():
    print("\n── update_source: non-zip upstream IPA fails cleanly ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0", ferrite="0.7.3")
    junk = b"\x1f\x8b\x08\x00" + b"x" * 4096
    fake.repos["claration/Feather"]["releases"].insert(0, release(
        "v2.10.0", False,
        ("Feather.ipa", len(junk), "https://up/feather-junk")))
    fake.add_download("https://up/feather-junk", junk)

    worked, failures = update_source_report()
    check("Feather" in failures, "the bad-IPA app is reported")
    check(worked is True, "the healthy app still downloaded")
    check(lib.load_current_releases()["Feather"]["version"] == "2.9.0",
          "recorded version was NOT advanced for the bad IPA")
    check(not list(lib.IPAS_DIR.glob("Feather*.ipa")),
          "the unusable download was not left in ipas/")


def test_per_app_failure_is_isolated():
    print("\n── update_source: one app's bad IPA fails that app only ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0", missing=("Nuvio Enhanced",))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Payload/App.app/", "")
        zf.writestr("Payload/App.app/binary", b"x" * 1000)
    fake.download_store["https://up/enhanced"] = buf.getvalue()

    worked, failures = update_source_report()
    check(failures == ["Nuvio Enhanced"],
          f"only the unreadable app failed (got {failures})")
    check(worked is False, "nothing was published")
    check(lib.load_current_releases()["Nuvio Enhanced"]["version"]
          == "0.5.1-beta", "recorded version was NOT advanced")
    check(not (lib.IPAS_DIR / "Nuvio-Enhanced.rel-0.5.1.ipa").exists(),
          "the rejected IPA was dropped")


def test_token_never_leaves_github_hosts():
    print("\n── download_file: token is scoped to GitHub hosts ──")
    tmp = Path(tempfile.mkdtemp())
    seen: list[dict] = []
    orig_urlopen = lib.urllib.request.urlopen

    class Resp:
        def read(self, n=-1):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def spy(req, timeout=None):
        seen.append(dict(req.headers))
        return Resp()

    lib.urllib.request.urlopen = spy
    try:
        _RealDownloadFile("https://evil.example/x.ipa",
                          tmp / "a.ipa", "SECRET")
        _RealDownloadFile("https://github.com/o/r/releases/download/t/a.ipa",
                          tmp / "b.ipa", "SECRET")
        check("Authorization" not in seen[0],
              "no token sent to a foreign host")
        check(seen[1].get("Authorization") == "Bearer SECRET",
              "token still sent to github.com")
        check(lib._is_github_host("https://objects.githubusercontent.com/x")
              and not lib._is_github_host("https://evil-github.com/x"),
              "github host check covers subdomains only")
        check(lib._auth("SECRET", "http://github.com/o/r/a.ipa") == {},
              "no token over plain http")
    finally:
        lib.urllib.request.urlopen = orig_urlopen


def test_write_json_is_atomic():
    print("\n── write_json: a crash mid-write keeps the old file ──")
    tmp = Path(tempfile.mkdtemp())
    target = tmp / "state.json"
    lib.write_json(target, {"a": 1})
    check(json.loads(target.read_text())["a"] == 1, "writes the file")
    try:
        lib.write_json(target, {"b": object()})
        check(False, "a non-serialisable value should raise")
    except TypeError:
        pass
    check(json.loads(target.read_text())["a"] == 1,
          "previous file left intact")
    check(not (tmp / "state.json.part").exists(), "no .part left behind")


def test_manual_drop_must_be_a_real_ipa():
    print("\n── update_source: a junk manual drop is rejected ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0")
    fake.seed_asset("HandMade.ipa", 4096)
    fake.add_download(asset_url("HandMade.ipa"), b"<!DOCTYPE html>nope")

    worked, failures = update_source_report()
    check(failures == ["HandMade.ipa"], f"the junk drop is reported ({failures})")
    check(worked is False, "nothing was published")
    check(not (lib.IPAS_DIR / "HandMade.ipa").exists(),
          "the unusable drop was removed from ipas/")


def test_manual_drop_name_matches_stored_asset():
    print("\n── update_source: a manual drop lands under GitHub's name ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0")
    fake.seed_asset("App(1).ipa", 4096)
    fake.add_download(asset_url("App(1).ipa"),
                      make_ipa("com.test.drop", "1.0", "Drop"))

    worked, failures = update_source_report()
    check(failures == [], f"the drop ingested cleanly ({failures})")
    check(worked is True, "the drop produced work")
    check((lib.IPAS_DIR / "App.1.ipa").exists(),
          "the file on disk carries GitHub's stored name")
    check(not (lib.IPAS_DIR / "App(1).ipa").exists(),
          "the raw name is never left behind")
    urls = {
        app["bundleIdentifier"]: app["downloadURL"].rsplit("/", 1)[-1]
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(urls.get("com.test.drop") == "App.1.ipa",
          f"repo.json points at the stored name (got {urls.get('com.test.drop')})")


def test_referenced_manual_drop_is_not_refetched():
    print("\n── update_source: an already-referenced asset is not re-downloaded ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0")
    fake.seed_asset("Custom.rel-1.0.ipa", 4096)
    fake.add_download(asset_url("Custom.rel-1.0.ipa"),
                      make_ipa("com.test.custom", "1.0", "Custom"))
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    repo["apps"].append(
        app_entry("com.test.custom", "Custom", asset_url("Custom.rel-1.0.ipa"))
    )
    lib.REPO_JSON.write_text(json.dumps(repo, indent=2), encoding="utf-8")

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(fake.downloads == [],
          f"the referenced asset was not re-downloaded (got {fake.downloads})")
    check(worked is False, "the run did no work")
    check(not (lib.IPAS_DIR / "Custom.rel-1.0.ipa").exists(),
          "the referenced asset was left off disk")


def test_stale_asset_does_not_replace_referenced_version():
    print("\n── update_source: an old build of a referenced app is not re-adopted ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0")
    old_name = "EeveeSpotifyReincarnated.rel-6.6.8_9.1.86.ipa"
    new_name = "EeveeSpotifyReincarnated.rel-7.0.1_9.2.0.ipa"
    fake.seed_asset(old_name, 4096)
    fake.seed_asset(new_name, 4096)
    fake.add_download(asset_url(old_name),
                      make_ipa("com.spotify.client", "9.1.86", "Spotify"))
    fake.add_download(asset_url(new_name),
                      make_ipa("com.spotify.client", "9.2.0", "Spotify"))
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    repo["apps"].append(
        app_entry("com.spotify.client", "EeveeSpotifyReincarnated",
                  asset_url(new_name))
    )
    lib.REPO_JSON.write_text(json.dumps(repo, indent=2), encoding="utf-8")

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is False, "no rebuild was needed")
    check(fake.downloads == [],
          f"the stale old build was not re-downloaded (got {fake.downloads})")
    spotify = next(
        app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
        if app["bundleIdentifier"] == "com.spotify.client"
    )
    check(spotify["downloadURL"].endswith(new_name),
          f"repo.json still points at the new build "
          f"(got {spotify['downloadURL']})")

    real = rel.GitHubRelease("test")
    real.api = fake.sync_api
    check(sr.sync_release("test", client=real) == 0, "sync_release exited 0")
    check(new_name in fake.assets, "the referenced build was kept")
    check(old_name not in fake.assets, "the stale build was deleted")


def test_sync_no_delete_uploads_but_deletes_nothing():
    print("\n── sync_release: --no-delete uploads but never deletes ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    lib.IPAS_DIR.mkdir(exist_ok=True)
    fake.seed_asset("Stale.ipa", 4096)
    (lib.IPAS_DIR / "Local.rel-1.0.ipa").write_bytes(
        make_ipa("com.test.local", "1.0", "Local"))

    real = rel.GitHubRelease("test")
    real.api = fake.sync_api
    check(sr.sync_release("test", client=real, no_delete=True) == 0,
          "sync_release --no-delete exited 0")
    check("Stale.ipa" in fake.assets, "the stale asset was not deleted")
    check("Local.rel-1.0.ipa" in fake.assets,
          "the local IPA was uploaded")


def test_display_name_override_renames_existing_app():
    print("\n── generate_repo: display_name overrides an existing entry ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0", missing=("Nuvio Enhanced",))
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    for app in repo["apps"]:
        if app["bundleIdentifier"] == "com.nuvio.enhancedmedia":
            app["name"] = "Old Name"
    lib.REPO_JSON.write_text(json.dumps(repo, indent=2), encoding="utf-8")

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is True, "the app was rebuilt")
    names = {
        app["bundleIdentifier"]: app["name"]
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(names["com.nuvio.enhancedmedia"] == "Nuvio Enhanced",
          f"display_name applied (got {names['com.nuvio.enhancedmedia']!r})")


def test_human_fields_survive_rebuild():
    print("\n── generate_repo: human-set fields survive a rebuild ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0", missing=("Nuvio Enhanced",))
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    for app in repo["apps"]:
        if app["bundleIdentifier"] == "com.nuvio.enhancedmedia":
            app.update({
                "tintColor": "ff00ff",
                "category": "games",
                "developerName": "Someone",
                "subtitle": "mine",
            })
    lib.REPO_JSON.write_text(json.dumps(repo, indent=2), encoding="utf-8")

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is True, "the app was rebuilt")
    entry = next(
        app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
        if app["bundleIdentifier"] == "com.nuvio.enhancedmedia"
    )
    check(entry["tintColor"] == "ff00ff", "tintColor kept")
    check(entry["category"] == "games", "category kept")
    check(entry["developerName"] == "Someone", "developerName kept")
    check(entry["subtitle"] == "mine", "subtitle kept")


def test_name_survives_rebuild_without_display_name():
    print("\n── generate_repo: a hand-set name survives with no display_name ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.9.0", missing=("Feather",))
    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    for app in repo["apps"]:
        if app["bundleIdentifier"] == "thewonderofyou.Feather":
            app["name"] = "Feather Renamed"
    lib.REPO_JSON.write_text(json.dumps(repo, indent=2), encoding="utf-8")

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is True, "the app was rebuilt")
    names = {
        app["bundleIdentifier"]: app["name"]
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(names["thewonderofyou.Feather"] == "Feather Renamed",
          f"hand-set name survived (got {names['thewonderofyou.Feather']!r})")


def test_asset_pattern_picks_the_variant():
    print("\n── find_ipa_asset: asset_pattern picks one variant ──")
    release_dict = {
        "tag_name": "v1",
        "assets": [
            {"name": "App.ipa", "size": 1,
             "browser_download_url": "https://up/app"},
            {"name": "App-GLASS.ipa", "size": 1,
             "browser_download_url": "https://up/glass"},
            {"name": "App-GLASSICONS.ipa", "size": 1,
             "browser_download_url": "https://up/icons"},
        ],
    }
    picked = lib.find_ipa_asset(release_dict, "GLASS")
    check(picked["name"] == "App-GLASS.ipa",
          f"the pattern picks its variant (got {picked['name']})")
    check(lib.find_ipa_asset(release_dict, None)["name"] == "App.ipa",
          "without a pattern the shortest name wins")

    nfb = {
        "tag_name": "v7.3.0",
        "assets": [
            {"name": "NeoFreeBird-sideloaded-Twitter_7.3.0_12.38.1.ipa",
             "size": 1, "browser_download_url": "https://up/tw"},
            {"name": "NeoFreeBird-sideloaded-X_7.3.0_12.38.1.ipa",
             "size": 1, "browser_download_url": "https://up/x"},
            {"name": "NeoFreeBird-trollstore-Twitter_7.3.0_12.38.1.tipa",
             "size": 1, "browser_download_url": "https://up/tip"},
        ],
    }
    picked = lib.find_ipa_asset(nfb, "sideloaded-Twitter")
    check(picked["name"] == "NeoFreeBird-sideloaded-Twitter_7.3.0_12.38.1.ipa",
          f"a two-segment pattern picks its build (got {picked['name']})")


def test_any_channel_tracks_newest_publishable_release():
    print("\n── latest_release_info: 'any' skips releases with no IPA ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    fake.add_repo("ppy/osu", "rhythm is just a *click* away!", "ppy", [
        release("2026.1026.0-tachyon", True,
                ("osu.iOS.ipa", 100, "https://up/osu"),
                ("install.exe", 100, "https://up/exe")),
        release("2026.1005.0-lazer", False, ("install.exe", 100, "https://up/exe")),
        release("2026.921.0-lazer", False,
                ("osu.iOS.ipa", 100, "https://up/osu")),
    ])

    info = lib.latest_release_info("ppy/osu", "any")
    check(info["tag"] == "2026.1026.0-tachyon",
          f"the newest publishable release wins (got {info['tag']})")
    check(info["version"] == "2026.1026.0-tachyon",
          "an 'any' release is recorded as a version, not a commit")
    info = lib.latest_release_info("ppy/osu", "stable")
    check(info["tag"] == "2026.921.0-lazer",
          f"a channel falls back past an IPA-less release (got {info['tag']})")


def test_nightly_channel_publishes_nig_name():
    print("\n── nightly tag: tracked as 'any', named nig ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    lib.SOURCES_JSON.write_text(json.dumps({"sources": [
        {"name": "ARMSX2", "repo": "ARMSX2/ARMSX2",
         "release_type": "any"},
    ]}, indent=2), encoding="utf-8")
    lib.CURRENT_RELEASES_JSON.unlink(missing_ok=True)
    fake.add_repo("ARMSX2/ARMSX2", "a PS2 emulator", "ARMSX2", [
        release("2.9.1", False, ("ARMSX2-macOS-arm64.tar.xz", 100, "https://up/tar")),
        release("nightly-20261104", True,
                ("ARMSX2-nightly-20261104-720f409f00-iOS-arm64.ipa", 100,
                 "https://up/nightly")),
    ])
    fake.add_download(
        "https://up/nightly",
        make_ipa("com.armsx2.ios.nightly", "2.6.0", "ARMSX2 Nightly"),
    )

    info = lib.latest_release_info("ARMSX2/ARMSX2", "nightly")
    check(info["tag"] == "nightly-20261104",
          f"the nightly channel picks the nightly tag (got {info['tag']})")
    info = lib.latest_release_info("ARMSX2/ARMSX2", "any")
    check(info["tag"] == "nightly-20261104",
          f"'any' picks it too (got {info['tag']})")

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is True, "the nightly build was fetched")
    check((lib.IPAS_DIR / "ARMSX2.nig-20261104.ipa").exists(),
          "the file is named .nig-, with the nightly prefix stripped")
    app = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"][0]
    check(app["downloadURL"].endswith("/ARMSX2.nig-20261104.ipa"),
          f"repo.json points at the new name (got {app['downloadURL']})")
    check(app["version"] == "20261104",
          f"the version is the tag's date, not the plist's 2.6.0-nightly "
          f"string (got {app['version']!r})")
    recorded = json.loads(
        lib.CURRENT_RELEASES_JSON.read_text(encoding="utf-8")
    )["ARMSX2"]
    check(recorded == {"release_type": "any",
                       "version": "nightly-20261104"},
          f"the raw tag is recorded (got {recorded})")


def test_any_channel_release_publishes_its_version():
    print("\n── update_source: an 'any' app publishes the release version ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    lib.SOURCES_JSON.write_text(json.dumps({"sources": [
        {"name": "Osu", "repo": "ppy/osu", "release_type": "any"},
    ]}, indent=2), encoding="utf-8")
    lib.CURRENT_RELEASES_JSON.unlink(missing_ok=True)
    fake.add_repo("ppy/osu", "rhythm is just a *click* away!", "ppy", [
        release("2026.1026.0-tachyon", True,
                ("osu.iOS.ipa", 100, "https://up/osu")),
        release("2026.1005.0-lazer", False, ("install.exe", 100, "https://up/exe")),
    ])
    fake.add_download(
        "https://up/osu",
        make_ipa("sh.ppy.osulazer", "1.0", "osu!", build="2026.1026.0"),
    )

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is True, "the app was fetched")
    apps = {
        app["bundleIdentifier"]: app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(apps["sh.ppy.osulazer"]["version"] == "2026.1026.0-tachyon",
          f"the release version is published, not the plist's 1.0 "
          f"(got {apps['sh.ppy.osulazer']['version']!r})")


def test_prerelease_suffix_stays_out_of_the_version():
    print("\n── a -beta tag publishes its bare version ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    lib.SOURCES_JSON.write_text(json.dumps({"sources": [
        {"name": "PSX3IOS", "repo": "xmiguel911x/PSX3IOS",
         "release_type": "any"},
    ]}, indent=2), encoding="utf-8")
    lib.CURRENT_RELEASES_JSON.unlink(missing_ok=True)
    fake.add_repo("xmiguel911x/PSX3IOS", "a PS3 emulator", "xmiguel911x", [
        release("v0.2.7-beta", True,
                ("PSX3IOS-beta.0.2.7-unsigned.ipa", 100, "https://up/psx")),
    ])
    fake.add_download(
        "https://up/psx",
        make_ipa("com.miguel.psx3ios", "0.2.7-beta", "PSX3IOS"),
    )

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is True, "the beta build was fetched")
    app = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"][0]
    check(app["downloadURL"].endswith("/PSX3IOS.rel-0.2.7.ipa"),
          f"the file name drops the suffix (got {app['downloadURL']})")
    check(app["version"] == "0.2.7"
          and app["versions"][0]["version"] == "0.2.7",
          f"the version drops it too (got {app['version']!r})")


def test_asset_pattern_change_refetches_the_variant():
    print("\n── update_source: a pattern change re-fetches the same version ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    lib.SOURCES_JSON.write_text(json.dumps({"sources": [
        {"name": "NeoFreeBird", "repo": "NeoFreeBird/app",
         "release_type": "stable", "asset_pattern": "sideloaded-Twitter",
         "display_name": "Twitter"},
    ]}, indent=2), encoding="utf-8")
    fake.add_repo("NeoFreeBird/app", "A modified Twitter app", "NeoFreeBird", [
        release("v7.3.0", False,
                ("NeoFreeBird-sideloaded-Twitter_7.3.0_12.38.1.ipa",
                 269779010, "https://up/tw"),
                ("NeoFreeBird-sideloaded-X_7.3.0_12.38.1.ipa",
                 273143491, "https://up/x")),
    ])
    fake.add_download("https://up/tw",
                      make_ipa("com.atebits.Tweetie2", "12.38.1", "Twitter"))
    fake.add_download("https://up/x",
                      make_ipa("com.atebits.Tweetie2", "12.38.1", "X"))
    lib.CURRENT_RELEASES_JSON.write_text(json.dumps({
        "NeoFreeBird": {"release_type": "stable", "version": "7.3.0"},
    }, indent=2), encoding="utf-8")
    fake.seed_asset("NeoFreeBird.rel-7.3.0.ipa", 273143491)
    seed_repo_json(tmp, [app_entry("com.atebits.Tweetie2", "X",
                                   asset_url("NeoFreeBird.rel-7.3.0.ipa"))])

    run_check()
    check("asset_pattern" not in lib.load_current_releases()["NeoFreeBird"],
          "check_releases records versions, not an unfetched pattern")

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(worked is True, "the app was rebuilt")
    check(fake.downloads == [("https://up/tw", "NeoFreeBird.rel-7.3.0.ipa")],
          f"the Twitter build was fetched (got {fake.downloads})")
    check(lib.load_current_releases()["NeoFreeBird"].get("asset_pattern")
          == "sideloaded-Twitter", "the pattern is recorded for next time")
    names = {
        app["bundleIdentifier"]: app["name"]
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(names["com.atebits.Tweetie2"] == "Twitter",
          f"the entry is renamed (got {names['com.atebits.Tweetie2']!r})")

    run_check()
    check(lib.load_current_releases()["NeoFreeBird"].get("asset_pattern")
          == "sideloaded-Twitter", "check_releases keeps the recorded pattern")
    fake.downloads.clear()
    worked, failures = update_source_report()
    check((worked, failures, fake.downloads) == (False, [], []),
          f"a settled app is not fetched again (got {fake.downloads})")


def test_release_notes_become_the_changelog():
    print("\n── update_source: release notes fill the version changelog ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    seed_up_to_date(fake, tmp, feather="2.8.0")

    def feather_entry():
        repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
        return next(
            app for app in repo["apps"]
            if app["bundleIdentifier"] == "thewonderofyou.Feather"
        )

    fake.repos["claration/Feather"]["releases"][0] = release(
        "v2.9.0", False, ("Feather.ipa", 1000, "https://up/feather"),
        body="  What's new in 2.9.0: faster installs.  ")
    fake.add_download("https://up/feather",
                      make_ipa("thewonderofyou.Feather", "2.9.0", "Feather"))

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    notes = feather_entry()["versions"][0].get("localizedDescription")
    check(notes == "What's new in 2.9.0: faster installs.",
          f"the release body becomes the changelog (got {notes!r})")

    # A build with no notes gets an empty string: clients show "undefined"
    # when the field is missing, and leave the section blank when it is empty.
    fake.repos["claration/Feather"]["releases"][0] = release(
        "v2.10.0", False, ("Feather.ipa", 1000, "https://up/feather2"))
    fake.add_download("https://up/feather2",
                      make_ipa("thewonderofyou.Feather", "2.10.0", "Feather"))

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    check(feather_entry()["versions"][0].get("localizedDescription") == "",
          "a build without notes has an empty changelog")


def test_changelog_markdown_is_flattened():
    print("\n── changelog: markdown is flattened to the text clients show ──")
    body = (
        "<!-- hidden -->\n"
        "# Version 7.3.0\n"
        "\n"
        "> **Alpha build** for testers\n"
        "\n"
        "## What's Changed\n"
        "* Fixed `install` crash\n"
        "- Added [search](https://x/pull/1)\n"
        "  - Nested **_bold italic_** item\n"
        "1. Step one\n"
        "\n"
        "![screenshot](https://x/y.png)\n"
        "---\n"
        "> [!TIP]\n"
        "~~Old~~ New &amp; improved\n"
        "```\n"
        "code line\n"
        "```\n"
    )
    expected = (
        "Version 7.3.0\n"
        "\n"
        "Alpha build for testers\n"
        "\n"
        "What's Changed\n"
        "• Fixed install crash\n"
        "• Added search\n"
        "• Nested bold italic item\n"
        "1. Step one\n"
        "\n"
        "screenshot\n"
        "\n"
        "Old New & improved\n"
        "\n"
        "code line"
    )
    got = _changelog({"body": body})
    check(got == expected, f"markdown flattened (got {got!r})")
    check(_changelog({"body": "> [!TIP]\r\n## Notes\r\n* a\r\n"})
          == "Notes\n• a", "a CRLF body flattens like an LF one")
    check(_changelog({"body": "<!-- nothing -->\n"}) == "",
          "a body holding only a comment counts as no notes")
    check(_changelog({"body": "x" * 5000}).endswith("…"),
          "an oversized body is cut with an ellipsis")


def test_category_comes_from_the_ipa():
    print("\n── generate_repo: the IPA's own category is used ──")
    tmp = Path(tempfile.mkdtemp())
    lib.SOURCES_JSON = tmp / "sources.json"
    lib.IPAS_DIR = tmp / "ipas"
    lib.ICONS_DIR = tmp / "icons"
    lib.REPO_JSON = tmp / "repo.json"
    lib.CURRENT_RELEASES_JSON = tmp / "current_releases.json"
    lib.IPAS_DIR.mkdir()

    (lib.IPAS_DIR / "Game.rel-1.0.ipa").write_bytes(make_ipa(
        "com.test.game", "1.0", "Game",
        category="public.app-category.games"))
    (lib.IPAS_DIR / "Plain.rel-1.0.ipa").write_bytes(make_ipa(
        "com.test.plain", "1.0", "Plain",
        category="public.app-category.something-new"))
    check(generate_repo() is True, "repo.json built")

    apps = {
        app["bundleIdentifier"]: app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(apps["com.test.game"]["category"] == "games",
          f"the declared category is mapped (got "
          f"{apps['com.test.game']['category']!r})")
    check(apps["com.test.plain"]["category"] == "utilities",
          "an unknown category falls back to utilities")
    check(lib.altstore_category("public.app-category.photo-video")
          == "photo-video",
          "AltStore's hyphenated category name is kept")
    check(lib.altstore_category("public.app-category.productivity")
          == "other",
          "an Apple category AltStore lacks becomes other")
    check(lib.altstore_category("public.app-category.music-games") == "games",
          "a game subcategory becomes games")

    repo = json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))
    for app in repo["apps"]:
        if app["bundleIdentifier"] == "com.test.game":
            app["category"] = "entertainment"
    lib.REPO_JSON.write_text(json.dumps(repo, indent=2), encoding="utf-8")
    check(generate_repo() is True, "the hand edit counts as a change")
    apps = {
        app["bundleIdentifier"]: app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(apps["com.test.game"]["category"] == "games",
          "the declared category replaces a hand-set one")


def test_permissions_come_from_the_ipa():
    print("\n── generate_repo: permissions come from the IPA ──")
    tmp = Path(tempfile.mkdtemp())
    lib.SOURCES_JSON = tmp / "sources.json"
    lib.IPAS_DIR = tmp / "ipas"
    lib.ICONS_DIR = tmp / "icons"
    lib.REPO_JSON = tmp / "repo.json"
    lib.CURRENT_RELEASES_JSON = tmp / "current_releases.json"
    lib.IPAS_DIR.mkdir()

    (lib.IPAS_DIR / "Siri.rel-1.0.ipa").write_bytes(make_ipa(
        "com.test.siri", "1.0", "Siri",
        entitlements={
            "application-identifier": "TEAM.com.test.siri",
            "com.apple.developer.team-identifier": "TEAM",
            "com.apple.developer.siri": True,
            "get-task-allow": True,
            "keychain-access-groups": ["TEAM.com.test.siri"],
        },
        privacy={
            "NSCameraUsageDescription": "Scan things",
            "NSMicrophoneUsageDescription": "Hear things",
            "CFBundleName": "ignored",
        },
    ))
    check(generate_repo() is True, "repo.json built")

    apps = {
        app["bundleIdentifier"]: app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(apps["com.test.siri"]["appPermissions"] == {
        "entitlements": [
            "com.apple.developer.siri",
            "get-task-allow",
            "keychain-access-groups",
        ],
        "privacy": {
            "NSCameraUsageDescription": "Scan things",
            "NSMicrophoneUsageDescription": "Hear things",
        },
    }, f"entitlements and privacy keys read from the bundle "
       f"(got {apps['com.test.siri']['appPermissions']})")

    (lib.IPAS_DIR / "Plain.rel-1.0.ipa").write_bytes(
        make_ipa("com.test.plain", "1.0", "Plain"))
    check(generate_repo() is True, "the second app was added")
    apps = {
        app["bundleIdentifier"]: app
        for app in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
    }
    check(apps["com.test.plain"]["appPermissions"] == {},
          "an unsigned build declares nothing")
    check(apps["com.test.siri"]["appPermissions"]["entitlements"]
          == ["com.apple.developer.siri", "get-task-allow",
              "keychain-access-groups"],
          "a signed build keeps what it declares")


def test_subtitle_is_derived_from_the_description():
    print("\n── generate_repo: a long description becomes a one-liner ──")
    tmp = Path(tempfile.mkdtemp())
    fake = build_fixture(tmp)
    long_desc = (
        "A tiny iOS music player with a long description that has to be cut "
        "down to a single line to sit under the app name in AltStore."
    )
    fake.repos["claration/Feather"]["desc"] = long_desc
    seed_up_to_date(fake, tmp, feather="2.8.0")
    fake.repos["claration/Feather"]["releases"][0] = release(
        "v2.9.0", False, ("Feather.ipa", 1000, "https://up/feather"))
    fake.add_download("https://up/feather",
                      make_ipa("thewonderofyou.Feather", "2.9.0", "Feather"))

    worked, failures = update_source_report()
    check(failures == [], f"nothing failed ({failures})")
    app = next(
        a for a in json.loads(lib.REPO_JSON.read_text(encoding="utf-8"))["apps"]
        if a["bundleIdentifier"] == "thewonderofyou.Feather"
    )
    check(app["subtitle"] == short_subtitle(long_desc)
          and app["subtitle"].endswith("…"),
          f"a long description is cut to a subtitle "
          f"(got {app['subtitle']!r})")
    check(short_subtitle("one two three four five", limit=10) == "one two…",
          "a long subtitle is cut on a word boundary")
    check(short_subtitle("") == "", "no description, no subtitle")


def main():
    print("=" * 60)
    print("  AltStore pipeline selftest")
    print("=" * 60)

    test_naming()
    test_ipa_without_dir_entries()
    test_crushed_icon_png()
    test_png_metadata_is_stripped()
    test_custom_upload_never_prints_the_link()
    test_prune_stale_icons()
    test_check_releases()
    test_check_releases_all_fail()
    test_channel_with_nothing_publishable_is_not_a_failure()
    test_removed_repo_is_skipped_not_failed()
    test_gone_repo_does_not_block_stale_asset_cleanup()
    test_transient_error_still_fails_the_run()
    test_update_source_unchanged()
    test_update_source_missing_asset()
    test_fetch_outcome_states()
    test_bundle_id_patch_failure_defers_the_app()
    test_http_error_verbose_no_retry()
    test_real_release_client_api()
    test_upload_streams_the_file_from_the_start()
    test_download_file_streams_to_disk()
    test_token_never_leaves_github_hosts()
    test_redirects_never_carry_the_token_off_github()
    test_same_version_rebuild()
    test_release_version_wins_only_when_it_is_newer()
    test_subtitle_never_repeats_the_description()
    test_release_pages_walk_past_page_one()
    test_failed_download_keeps_state()
    test_failed_api_never_ingests_a_stale_asset()
    test_release_notes_become_the_changelog()
    test_changelog_markdown_is_flattened()
    test_category_comes_from_the_ipa()
    test_permissions_come_from_the_ipa()
    test_subtitle_is_derived_from_the_description()
    test_ipa_problem_detects_junk()
    test_write_json_is_atomic()
    test_asset_pattern_picks_the_variant()
    test_any_channel_tracks_newest_publishable_release()
    test_nightly_channel_publishes_nig_name()
    test_any_channel_release_publishes_its_version()
    test_prerelease_suffix_stays_out_of_the_version()
    test_asset_pattern_change_refetches_the_variant()
    test_corrupt_upstream_ipa()
    test_undecodable_archives_fail_one_app()
    test_unreadable_release_does_not_refetch_everything()
    test_removed_app_stays_removed()
    test_changed_bundle_id_replaces_the_old_entry()
    test_sync_keeps_assets_the_live_source_names()
    test_rate_limits_are_retried()
    test_per_app_failure_is_isolated()
    test_manual_drop_must_be_a_real_ipa()
    test_manual_drop_name_matches_stored_asset()
    test_referenced_manual_drop_is_not_refetched()
    test_stale_asset_does_not_replace_referenced_version()
    test_sync_no_delete_uploads_but_deletes_nothing()
    test_display_name_override_renames_existing_app()
    test_human_fields_survive_rebuild()
    test_name_survives_rebuild_without_display_name()
    test_invalid_custom_ipa()
    fake = test_update_source_bump_and_recovery()
    test_add_custom_ipa(fake)
    test_sync_release(fake)
    test_custom_upload_version_and_release_changelog()

    print(f"\n✅ ALL {PASS} CHECKS PASSED")


if __name__ == "__main__":
    main()
