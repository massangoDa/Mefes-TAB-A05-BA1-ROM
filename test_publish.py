"""Publish-ready paths: ROM download, device extraction, root prep."""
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
        assert "端末から取り出す" in str(exc)
    # Pre-patch extraction: known base, still not flashable.
    dest = core.extracted_image_path(img, tmp_path / "cache")
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"base")
    try:
        core.resolve_image(m, img, tmp_path, tmp_path / "cache", fetch=True)
        raise AssertionError("must fail")
    except ValueError as exc:
        assert "パッチ適用が未完了" in str(exc)


class _Proc:
    def __init__(self, data, rc=0, err=b""):
        self.stdout = io.BytesIO(data)
        self.stderr = io.BytesIO(err)
        self._rc = rc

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
    assert "if=/dev/block/by-name/vbmeta" in seen[0]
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
                    "fossifyclock", "fossifygallery", "webview"]
    ready, _ = core.root_ready(m)
    assert not ready  # disabled until pinned SHA + on-device A/B


def test_vendor_patch_applies_and_rejects_unknown(tmp_path):
    base, target = b"base-vendor-bytes!", b"BASE-vendor-BYTES!"
    import base64 as b64
    patch = {"target_sha256": hashlib.sha256(target).hexdigest(),
             "target_size": len(target),
             "bases": {hashlib.sha256(base).hexdigest(): {
                 "label": "test", "size": len(base),
                 "runs": [[0, b64.b64encode(target[:4]).decode()],
                          [12, b64.b64encode(target[12:]).decode()]]}}}
    pp = tmp_path / "vendor-patch.json"
    pp.write_text(json.dumps(patch))
    src = tmp_path / "vendor.img"; src.write_bytes(base)
    out = core.apply_vendor_patch(src, tmp_path / "out.img", pp)
    assert out.read_bytes() == target
    src.write_bytes(b"unknown-base-bytes")
    try:
        core.apply_vendor_patch(src, tmp_path / "out2.img", pp)
        raise AssertionError("must refuse unknown base")
    except ValueError:
        pass
    assert not (tmp_path / "out2.img").exists()


def test_resolve_vendor_auto_patches_extraction(tmp_path):
    base, target = b"base-vendor-bytes!", b"BASE-vendor-BYTES!"
    import base64 as b64
    patch = {"target_sha256": hashlib.sha256(target).hexdigest(),
             "target_size": len(target),
             "bases": {hashlib.sha256(base).hexdigest(): {
                 "label": "test", "size": len(base),
                 "runs": [[0, b64.b64encode(target).decode()]]}}}
    (tmp_path / "vendor-patch.json").write_text(json.dumps(patch))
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
