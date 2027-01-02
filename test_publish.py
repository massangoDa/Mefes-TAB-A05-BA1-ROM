"""Publish-ready paths: ROM download, device extraction, root prep."""
import base64
import hashlib
import io
import json
from pathlib import Path

import installer_core as core


def _manifest(tmp_path, data=b"system-bytes", **kw):
    img = core.ImageEntry(
        partition="system", file="images/system.img",
        sha256=hashlib.sha256(data).hexdigest(), size=len(data),
        source="release")
    return core.Manifest(name="Mefes", version="9.9-test",
                         model=core.SUPPORTED_MODEL,
                         product=core.SUPPORTED_PRODUCT, images=[img],
                         release_repo="owner/Mefes-Tools",
                         release_tag="v9.9-test", **kw), img, data


class _Resp(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_image_url_is_tag_pinned(tmp_path):
    m, img, _ = _manifest(tmp_path)
    assert core.image_url(m, img) == (
        "https://github.com/owner/Mefes-Tools/releases/download/"
        "v9.9-test/system.img")


def test_download_image_verifies_and_caches(tmp_path):
    m, img, data = _manifest(tmp_path)
    calls = []
    path = core.download_image(
        m, img, tmp_path / "cache",
        opener=lambda req, timeout=0: calls.append(req.full_url) or _Resp(data))
    assert path.read_bytes() == data
    # Second call reuses cache without network.
    again = core.download_image(
        m, img, tmp_path / "cache",
        opener=lambda req, timeout=0: (_ for _ in ()).throw(AssertionError))
    assert again == path and len(calls) == 1


def test_download_image_sha_mismatch_discarded(tmp_path):
    m, img, _ = _manifest(tmp_path)
    try:
        core.download_image(m, img, tmp_path / "cache",
                            opener=lambda req, timeout=0: _Resp(b"x" * img.size),
                            retries=0)
        raise AssertionError("must fail")
    except ValueError as exc:
        assert "SHA-256不一致" in str(exc)
    assert not list((tmp_path / "cache").glob("*.part"))
    assert not (tmp_path / "cache" / "system.img").exists()


def test_bundled_image_wins_over_download(tmp_path):
    m, img, data = _manifest(tmp_path)
    bundled = tmp_path / img.file
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(data)
    assert core.resolve_image(m, img, tmp_path, tmp_path / "cache",
                              fetch=True) == bundled


def test_device_image_not_in_mefes_release(tmp_path):
    img = core.ImageEntry(partition="vendor", file="images/vendor.img",
                          sha256="0" * 64, size=4, source="device",
                          accepted_extract_sha256=[
                              hashlib.sha256(b"base").hexdigest()])
    m = core.Manifest(name="Mefes", version="1", model=core.SUPPORTED_MODEL,
                      product=core.SUPPORTED_PRODUCT, images=[img],
                      release_repo="owner/Mefes-Tools", release_tag="v1")
    assert core.image_url(m, img) == ""
    try:
        core.resolve_image(m, img, tmp_path, tmp_path / "cache", fetch=True)
        raise AssertionError("must fail")
    except FileNotFoundError as exc:
        assert "端末から自動で取り出します" in str(exc)
    # Pre-patch extraction: generation from rules in code; unknown base refused, never flashable.
    dest = core.extracted_image_path(img, tmp_path / "cache")
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"base")
    try:
        core.resolve_image(m, img, tmp_path, tmp_path / "cache", fetch=True)
        raise AssertionError("must fail")
    except ValueError as exc:
        assert "想定外の素イメージ" in str(exc)


class _Proc:
    def __init__(self, data, rc=0, err=b""):
        # Device side base64-encodes (recovery adbd CRLF-safe).
        self.stdout = io.BytesIO(base64.b64encode(data))
        self.stderr = io.BytesIO(err)
        self._rc = rc
        self.returncode = rc

    def communicate(self, timeout=None):
        return self.stdout.read(), self.stderr.read()

    def wait(self):
        return self._rc


def test_extract_device_image(tmp_path):
    data = b"v" * 100
    img = core.ImageEntry(partition="vbmeta", file="images/vbmeta.img",
                          sha256=hashlib.sha256(data).hexdigest(),
                          size=len(data), source="device")
    seen = []
    path = core.extract_device_image(
        "adb", img, tmp_path / "cache", serial="S1",
        popen=lambda cmd, **kw: seen.append(cmd) or _Proc(data))
    assert path.read_bytes() == data
    assert "if=/dev/block/by-name/vbmeta" in " ".join(seen[0])
    assert "2>/dev/null" in " ".join(seen[0])
    # Short read is discarded, never kept.
    try:
        core.extract_device_image(
            "adb", img, tmp_path / "cache2",
            popen=lambda cmd, **kw: _Proc(b"short"))
        raise AssertionError("must fail")
    except ValueError:
        pass
    assert not list((tmp_path / "cache2").rglob("*.part"))


def test_root_default_off_and_not_ready(tmp_path):
    m, _, _ = _manifest(tmp_path, root={"enabled": False,
                                        "version": "27.0", "sha256": ""})
    ready, why = core.root_ready(m)
    assert not ready and why
    assert core.InstallOptions().root_magisk is False
    steps = core.build_plan(m, tmp_path, core.InstallOptions(
        wipe=True, profile="first", root_magisk=True))
    root = [s for s in steps if s.kind == "root_patch"]
    assert len(root) == 1 and root[0].optional and not root[0].destructive
    # Without a runner the optional step fails soft (partial success).
    ctx = {}
    ok = core.execute_plan(root, dry_run=False, context=ctx)
    assert ok and ctx["partial_failures"]


def test_real_manifest_publish_shape():
    here = Path(__file__).parent
    m = core.Manifest.load(here / "manifest.json")
    assert m.image("system").source == "release"
    assert m.image("vendor").source == "device"
    assert m.image("vbmeta").source == "device"
    assert core.image_url(m, m.image("system")).endswith(
        f"/{m.release_tag}/system.img")
    assert core.image_url(m, m.image("vendor")) == ""
    apps = [a.id for a in core.load_apps(here / "manifest.json")]
    assert apps == ["firefox", "lawnchair", "materialfiles",
                    "fossifyclock", "fossifygallery", "webview",
                    "aurorastore"]
    ready, _ = core.root_ready(m)
    assert ready  # pinned SHA + on-device A/B passed, default OFF in GUI


def test_vendor_patch_rejects_unknown_base(tmp_path):
    src = tmp_path / "vendor.img"
    src.write_bytes(b"unknown-base-bytes")
    try:
        core.apply_vendor_patch(src, tmp_path / "out.img")
        raise AssertionError("must refuse unknown base")
    except ValueError:
        pass
    assert not (tmp_path / "out.img").exists()
    # No distributed patch fragments: generation is rules in code.
    assert not (Path(__file__).parent / "vendor-patch.json").exists()
    assert core.VENDOR_TARGET_SHA256 in (
        "53e3c9bbe3f4f9c126a270d0943884603f7e48ec14a0029173bfa1d6e0aa7d0f")
    assert len(core.VENDOR_BASE_SHA256) == 4


def test_vendor_text_rules():
    fstab = ("x /data ext4 noatime wait,check,quota,resize,"
             "reservedsize=128m,forcefdeorfbe=/dev/block/platform/"
             "bootdevice/by-name/metadata\n")
    out = core._vendor_fstab(fstab)
    assert out.endswith("reservedsize=128m,formattable\n")
    assert core._vendor_fstab(out) == out  # idempotent
    rc = b"on fs\n    setprop ro.crypto.type none\n    mount_all /vendor/etc/fstab.mt8168\n"
    assert core._vendor_init_rc(rc) == (
        b"on fs\n    mount_all /vendor/etc/fstab.mt8168\n")
    handheld = ('<permissions>\n'
                '    <feature name="android.hardware.camera" />\n'
                '    <feature name="android.hardware.wifi" />\n'
                '    <feature name="android.hardware.telephony" />\n'
                '</permissions>\n')
    out = core._vendor_handheld_xml(handheld)
    assert "camera" not in out and "telephony" not in out
    assert "android.hardware.wifi" in out
    camera = ('<permissions>\n'
              '    <feature name="android.hardware.camera.any" />\n'
              '</permissions>\n')
    assert "<feature" not in core._vendor_camera_xml(camera)
    prop = ("ro.product.board=PixelTouch Next\n"
            "ro.product.vendor.manufacturer=Google\n"
            "ro.product.vendor.model=PixelTouch Next\n"
            "ro.product.vendor.brand=google\n")
    out = core._vendor_build_prop(prop)
    assert "PixelTouch" not in out and "Mefes vanilla" in out
    assert core._vendor_build_prop(out) == out  # idempotent


def test_resolve_vendor_auto_patches_extraction(tmp_path, monkeypatch):
    base, target = b"base-vendor-bytes!", b"BASE-vendor-BYTES!"
    calls = []

    def fake_patch(src, dest):
        calls.append((src, dest))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(target)
        return dest

    monkeypatch.setattr(core, "apply_vendor_patch", fake_patch)
    img = core.ImageEntry(
        partition="vendor", file="images/vendor.img",
        sha256=hashlib.sha256(target).hexdigest(), size=len(target),
        source="device",
        accepted_extract_sha256=[hashlib.sha256(base).hexdigest()])
    m = core.Manifest(name="Mefes", version="1", model=core.SUPPORTED_MODEL,
                      product=core.SUPPORTED_PRODUCT, images=[img])
    dest = core.extracted_image_path(img, tmp_path / "cache")
    dest.parent.mkdir(parents=True); dest.write_bytes(base)
    got = core.resolve_image(m, img, tmp_path, tmp_path / "cache")
    assert got.read_bytes() == target
    assert len(calls) == 1

def test_root_patch_files_and_entry(tmp_path):
    import zipfile
    apk = tmp_path / "Magisk.apk"
    with zipfile.ZipFile(apk, "w") as zf:
        for src in core.MAGISK_PATCH_FILES:
            zf.writestr(src, b"x")
    out = core.extract_magisk_patch_files(apk, tmp_path / "patch")
    assert {f.name for f in out} == set(core.MAGISK_PATCH_FILES.values())
    # Missing payload is refused, never patched with half a toolset.
    bad = tmp_path / "bad.apk"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("assets/boot_patch.sh", b"x")
    try:
        core.extract_magisk_patch_files(bad, tmp_path / "patch2")
        raise AssertionError("must refuse incomplete APK")
    except ValueError:
        pass
    m, _, _ = _manifest(tmp_path, root={
        "enabled": True, "version": "27.0", "sha256": "a" * 64,
        "size": 1, "url": "https://example.invalid/Magisk.apk"})
    ready, _ = core.root_ready(m)
    assert ready
    app = core.magisk_app_entry(m)
    assert app.package == "com.topjohnwu.magisk"
    assert app.file == "Magisk-v27.0.apk" and app.sha256 == "a" * 64
    assert "LEGACYSAR=true" in core.ROOT_PATCH_ENV
    assert "PATCHVBMETAFLAG=false" in core.ROOT_PATCH_ENV
    # Patch runs on booted Android like the app; BOOTMODE=false drops
    # PREINITDEVICE from the config and the app demands a reflash.
    assert "BOOTMODE=true" in core.ROOT_PATCH_ENV
    assert "BOOTMODE=false" not in core.ROOT_PATCH_ENV


def test_download_image_reports_progress_phases(tmp_path):
    m, img, data = _manifest(tmp_path, data=b"x" * 100000)
    events = []
    core.download_image(
        m, img, tmp_path / "cache",
        opener=lambda req, timeout=0: _Resp(data),
        progress=lambda p, d, t, phase: events.append((p, d, t, phase)))
    phases = [e[3] for e in events]
    assert "取得" in phases and "確認" in phases
    # Work units cover download + hash, ending at 100%.
    assert events[-1][1] == events[-1][2] == img.size * 2


def test_sha256_file_memoized(tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"hello" * 1000)
    first = core.sha256_file(f)
    seen = []
    second = core.sha256_file(f, progress=lambda d, t: seen.append((d, t)))
    assert first == second
    assert seen == [(f.stat().st_size, f.stat().st_size)]


# ------------------------------------------- PixelTouch fetch (2027-01-02)
# Order: valid cache -> PixelTouch official package (range-fetch
# only vendor/vbmeta entries) -> device extraction.  Mefes itself
# distributes neither image.

def _pixeltouch_fixture(tmp_path, vendor_data=None, vbmeta_data=None):
    import zipfile
    vendor_data = vendor_data if vendor_data is not None else b"V" * 5000
    vbmeta_data = vbmeta_data if vbmeta_data is not None else b"B" * 3000
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # A large unrelated entry: range fetch must not transfer it.
        import random
        zf.writestr("Next/files/imgs/system.img",
                    random.Random(1).randbytes(300000))
        zf.writestr("Next/files/imgs/vendor.img", vendor_data)
        zf.writestr("Next/files/imgs/vbmeta.img", vbmeta_data)
    package = buf.getvalue()
    entries = {}
    imgs = []
    with zipfile.ZipFile(io.BytesIO(package)) as zf:
        for part, data in (("vendor", vendor_data),
                           ("vbmeta", vbmeta_data)):
            info = zf.getinfo(f"Next/files/imgs/{part}.img")
            digest = hashlib.sha256(data).hexdigest()
            entries[part] = {
                "entry": info.filename, "size": info.file_size,
                "compressed_size": info.compress_size,
                "sha256": digest}
            imgs.append(core.ImageEntry(
                partition=part, file=f"images/{part}.img",
                sha256=digest, size=len(data), source="device",
                accepted_extract_sha256=[digest]))
    manifest = core.Manifest(
        name="Mefes", version="t", model=core.SUPPORTED_MODEL,
        product=core.SUPPORTED_PRODUCT, images=imgs)
    return manifest, imgs, package, entries


class _RangeResp(io.BytesIO):
    def __init__(self, data, status=206, headers=None, url=""):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}
        self._url = url

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _range_opener(package, calls, redirect=False):
    def opener(req, timeout=0):
        calls.append((req.full_url, req.headers.get("Range")))
        rng = req.headers.get("Range") or ""
        assert rng.startswith("bytes="), rng
        start, end = (int(x) for x in rng[6:].split("-"))
        body = package[start:end + 1]
        return _RangeResp(
            body, status=206,
            headers={"Content-Range":
                     f"bytes {start}-{end}/{len(package)}",
                     "Content-Length": str(len(body))},
            url=("https://release-assets.githubusercontent.com/x"
                 if redirect else req.full_url))
    return opener


def _fetch_kw(package, entries, opener, **kw):
    return dict(opener=opener, url="https://example.invalid/pkg.zip",
                entries=entries, package_size=len(package),
                package_sha256=hashlib.sha256(package).hexdigest(),
                **kw)


def test_pixeltouch_range_fetch_only_needed_entries(tmp_path):
    _m, imgs, package, entries = _pixeltouch_fixture(tmp_path)
    calls, events, statuses, stats = [], [], [], {}
    got = core.fetch_pixeltouch_images(
        imgs, tmp_path / "cache",
        progress=lambda p, d, t, phase: events.append((p, d, t, phase)),
        status=statuses.append, stats=stats,
        **_fetch_kw(package, entries, _range_opener(package, calls)))
    assert got["vendor"].read_bytes() == b"V" * 5000
    assert got["vbmeta"].read_bytes() == b"B" * 3000
    # Landed in extracted/ cache, nowhere else.
    assert got["vendor"] == core.extracted_image_path(
        imgs[0], tmp_path / "cache")
    # Transferred far less than the whole package (system entry
    # alone is ~1 MB raw in the fixture).
    assert stats["range"] is True
    assert stats["transferred"] < len(package)
    assert all(rng for _url, rng in calls)
    assert any(phase == "取得" for *_x, phase in events)
    assert any("%" in s for s in statuses)


def test_pixeltouch_range_fetch_follows_redirect(tmp_path):
    # GitHub release assets redirect to signed storage; urllib's
    # opener follows it, so a different final URL must be accepted
    # (bytes are pinned by SHA-256, not by final URL).
    _m, imgs, package, entries = _pixeltouch_fixture(tmp_path)
    calls = []
    got = core.fetch_pixeltouch_images(
        imgs, tmp_path / "cache",
        **_fetch_kw(package, entries,
                    _range_opener(package, calls, redirect=True)))
    assert got["vbmeta"].read_bytes() == b"B" * 3000
    assert calls and all(
        url == "https://example.invalid/pkg.zip" for url, _r in calls)


def test_pixeltouch_range_ignored_falls_back_to_full(tmp_path):
    _m, imgs, package, entries = _pixeltouch_fixture(tmp_path)
    calls = []

    def opener(req, timeout=0):
        calls.append(req.headers.get("Range"))
        # Server ignores Range: 200 with the whole package, both
        # for the range attempt and the deliberate full download.
        return _RangeResp(package, status=200,
                          headers={"Content-Length": str(len(package))})

    stats = {}
    got = core.fetch_pixeltouch_images(
        imgs, tmp_path / "cache", stats=stats,
        **_fetch_kw(package, entries, opener))
    assert got["vendor"].read_bytes() == b"V" * 5000
    assert stats["range"] is False
    assert calls[0] and calls[-1] is None  # range try, then full GET
    # The downloaded package is deleted afterwards.
    assert not list((tmp_path / "cache").glob("*.part"))
    assert not list((tmp_path / "cache").glob("pixeltouch-package*"))


def test_pixeltouch_404_falls_through_to_device_path(tmp_path):
    import urllib.error
    manifest, imgs, package, entries = _pixeltouch_fixture(tmp_path)
    statuses = []

    def opener(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 404, "gone",
                                     None, None)

    base = tmp_path / "base"; base.mkdir()
    try:
        core.ensure_device_images(
            manifest, imgs, base, tmp_path / "cache",
            device_mode="none", adb="", status=statuses.append,
            pixeltouch_opener=opener, pixeltouch_entries=entries,
            pixeltouch_url="https://example.invalid/pkg.zip",
            pixeltouch_package_size=len(package),
            pixeltouch_package_sha256=hashlib.sha256(
                package).hexdigest())
        raise AssertionError("must fall through to device path")
    except ValueError as exc:
        # Device-extraction path was reached (it asks for the
        # device), not a silent network dead end.
        assert "端末をUSBでつないで" in str(exc)
    assert any("PixelTouch公式から取得できませんでした" in s
               and "端末から取り出します" in s for s in statuses)


def test_pixeltouch_hash_mismatch_refused_and_falls_back(tmp_path):
    manifest, imgs, package, entries = _pixeltouch_fixture(tmp_path)
    # Pin a wrong vendor hash: fetched bytes must be discarded.
    entries["vendor"] = dict(entries["vendor"], sha256="0" * 64)
    imgs[0].accepted_extract_sha256 = ["0" * 64]
    statuses = []
    base = tmp_path / "base"; base.mkdir()
    try:
        core.ensure_device_images(
            manifest, imgs, base, tmp_path / "cache",
            device_mode="none", adb="", status=statuses.append,
            pixeltouch_opener=_range_opener(package, []),
            pixeltouch_entries=entries,
            pixeltouch_url="https://example.invalid/pkg.zip",
            pixeltouch_package_size=len(package),
            pixeltouch_package_sha256=hashlib.sha256(
                package).hexdigest())
        raise AssertionError("must fall through to device path")
    except ValueError as exc:
        assert "端末をUSBでつないで" in str(exc)
    assert any("取得できませんでした" in s for s in statuses)
    # Unverified vendor bytes were not kept.
    assert not core.extracted_image_path(
        imgs[0], tmp_path / "cache").exists()
    assert not list((tmp_path / "cache").rglob("*.part"))


def test_pixeltouch_cache_hit_skips_network(tmp_path):
    manifest, imgs, package, entries = _pixeltouch_fixture(tmp_path)
    cache = tmp_path / "cache"
    for img, data in zip(imgs, (b"V" * 5000, b"B" * 3000)):
        dest = core.extracted_image_path(img, cache)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    def opener(req, timeout=0):
        raise AssertionError("network must not be touched on cache hit")

    got = core.fetch_pixeltouch_images(
        imgs, cache, **_fetch_kw(package, entries, opener))
    assert got["vendor"].read_bytes() == b"V" * 5000
    # And through ensure: resolved from cache, no device needed.
    base = tmp_path / "base"; base.mkdir()
    resolved = core.ensure_device_images(
        manifest, imgs, base, cache, device_mode="none", adb="",
        pixeltouch_opener=opener, pixeltouch_entries=entries,
        pixeltouch_url="https://example.invalid/pkg.zip",
        pixeltouch_package_size=len(package),
        pixeltouch_package_sha256=hashlib.sha256(package).hexdigest())
    assert set(resolved) == {"vendor", "vbmeta"}


def test_pixeltouch_pins_match_real_manifest():
    here = Path(__file__).parent
    m = core.Manifest.load(here / "manifest.json")
    for part in ("vendor", "vbmeta"):
        img = m.image(part)
        spec = core.PIXELTOUCH_ENTRIES[part]
        assert core._pixeltouch_compatible(img)
        assert spec["size"] == img.size
        assert spec["sha256"] in img.accepted_extract_sha256
    # vbmeta: package copy is byte-identical to the manifest
    # (stock) vbmeta, so no new allowlist entry was invented.
    assert core.PIXELTOUCH_ENTRIES["vbmeta"]["sha256"] == \
        m.image("vbmeta").sha256
    # vendor: package copy is an approved conversion base.
    assert core.PIXELTOUCH_ENTRIES["vendor"]["sha256"] in \
        core.VENDOR_BASE_SHA256
    assert core.PIXELTOUCH_PACKAGE_URL.startswith(
        "https://github.com/CPadPixelTouch/PixelTouch/releases/"
        "download/v3.0.0/")


def test_tools_version_decoupled_from_rom_cache_and_download():
    # Tools-only patch release: ROM version/release_tag stay pinned so
    # existing users keep their rom/<version>/ cache and the system.img
    # download still points at the v3.3-avb42 assets.
    here = Path(__file__).parent
    m = core.Manifest.load(here / "manifest.json")
    assert m.tools_version == "3.3.1"
    assert m.version == "3.3-avb42"
    assert m.release_tag == "v3.3-avb42"
    assert m.display_version == "3.3.1 (ROM 3.3-avb42)"
    cache = core.default_rom_cache_dir(m, platform="linux",
                                       home=Path("/home/x"), environ={})
    assert cache.parts[-3:] == ("Mefes", "rom", "3.3-avb42")
    assert core.image_url(m, m.image("system")).endswith(
        "/releases/download/v3.3-avb42/system.img")
    # No tools_version -> display falls back to the ROM version.
    m2 = core.Manifest(name="Mefes", version="1", model=m.model,
                       product=m.product, images=m.images)
    assert m2.display_version == "1"
