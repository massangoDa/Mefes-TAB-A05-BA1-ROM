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


def test_device_image_never_downloaded(tmp_path):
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
