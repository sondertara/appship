from types import SimpleNamespace

import pytest

from appship.plugins_builtin import zcode
from appship.util import AppShipError

_MANIFEST = """version: 3.19.0
files:
    - url: https://cdn.example.test/3.19.0/linux-x64/ZCode-3.19.0-linux-x64.deb
      sha512: deb-sha
      size: 1
    - url: https://cdn.example.test/3.19.0/linux-x64/ZCode-3.19.0-linux-x64.AppImage
      sha512: appimage-sha
      size: 2
path: https://cdn.example.test/3.19.0/linux-x64/ZCode-3.19.0-linux-x64.AppImage
sha512: appimage-sha
"""


def _app(version="3.18.2", app_id="zcode", kind="appimage", name="ZCode"):
    return SimpleNamespace(id=app_id, name=name, kind=kind, version=version, data={})


def test_zcode_matches_id_and_appimage_name():
    assert zcode.match(_app())
    assert zcode.match(_app(app_id="zcode-other", name="ZCode"))
    assert not zcode.match(_app(app_id="other", name="ZCode CLI"))
    assert not zcode.match(_app(app_id="other", kind="deb", name="ZCode"))


def test_zcode_match_file_only_for_zcode_appimage():
    assert zcode.match_file("/tmp/ZCode-3.18.2-linux-x64.AppImage", {"kind": "appimage", "meta": {"app_name": "ZCode"}})
    assert not zcode.match_file(
        "/tmp/ZCode-3.18.2-linux-x64.AppImage", {"kind": "appimage", "meta": {"app_name": "Other"}}
    )
    assert not zcode.match_file("/tmp/zcode.deb", {"kind": "deb"})
    assert zcode.app_id({"app_name": "ZCode"}) == "zcode"


def test_zcode_check_picks_appimage_from_manifest(monkeypatch):
    seen = {}

    def fake_request(url, headers=None, timeout=20, limit=None, method="GET"):
        seen["url"] = url
        seen["headers"] = headers
        return 200, _MANIFEST.encode(), {}

    monkeypatch.setattr(zcode, "HOST_ARCH", "x86_64")
    monkeypatch.setattr(zcode, "http_request", fake_request)

    update = zcode.check(_app())

    assert seen["url"].startswith("https://zcode.z.ai/api/v1/releases/electron/manifest?")
    assert "platform=linux-x86_64" in seen["url"]
    assert "channel=1" in seen["url"]
    assert seen["headers"]["X-Platform"] == "linux-x86_64"
    assert seen["headers"]["X-Release-Channel"] == "1"
    assert update.status == "update"
    assert update.remote == "3.19.0"
    assert update.download_url.endswith("ZCode-3.19.0-linux-x64.AppImage")
    assert update.filename == "ZCode-3.19.0-linux-x64.AppImage"
    assert update.checksums == {"sha512": "appimage-sha"}
    assert update.kind == "appimage"
    assert update.source == "ZCode 更新接口"


def test_zcode_check_maps_aarch64(monkeypatch):
    seen = {}

    def fake_request(url, headers=None, timeout=20, limit=None, method="GET"):
        seen["url"] = url
        seen["headers"] = headers
        return 200, _MANIFEST.encode(), {}

    monkeypatch.setattr(zcode, "HOST_ARCH", "aarch64")
    monkeypatch.setattr(zcode, "http_request", fake_request)

    zcode.check(_app())

    assert "platform=linux-aarch64" in seen["url"]
    assert seen["headers"]["X-Platform"] == "linux-aarch64"


def test_zcode_check_unsupported_arch_has_no_source(monkeypatch):
    monkeypatch.setattr(zcode, "HOST_ARCH", "armv7h")
    update = zcode.check(_app())
    assert update.status == "none"
    assert "armv7h" in update.detail


def test_zcode_check_requires_appimage(monkeypatch):
    manifest = "version: 3.19.0\nfiles:\n    - url: https://cdn.example.test/ZCode.deb\n      sha512: deb-sha\n"

    monkeypatch.setattr(zcode, "HOST_ARCH", "x86_64")
    monkeypatch.setattr(zcode, "http_request", lambda *a, **k: (200, manifest.encode(), {}))

    with pytest.raises(AppShipError, match="AppImage"):
        zcode.check(_app())


def test_zcode_check_requires_version(monkeypatch):
    manifest = "files:\n    - url: https://cdn.example.test/ZCode.AppImage\n      sha512: appimage-sha\n"

    monkeypatch.setattr(zcode, "HOST_ARCH", "x86_64")
    monkeypatch.setattr(zcode, "http_request", lambda *a, **k: (200, manifest.encode(), {}))

    with pytest.raises(AppShipError, match="版本号"):
        zcode.check(_app())


def test_zcode_check_handles_empty_manifest(monkeypatch):
    monkeypatch.setattr(zcode, "HOST_ARCH", "x86_64")
    monkeypatch.setattr(zcode, "http_request", lambda *a, **k: (404, b"", {}))

    with pytest.raises(AppShipError, match="manifest"):
        zcode.check(_app())
