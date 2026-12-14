"""ZCode (Z.ai) — official manifest update check.

The bundled ``resources/app-update.yml`` is a development placeholder
(``provider: generic`` / ``url: http://localhost:8081``), so appship's
AppImage discovery cannot use it and caches ``update_source: none``.

The desktop updater talks to a custom manifest provider instead:

  GET https://zcode.z.ai/api/v1/releases/electron/manifest?platform=linux-<arch>&channel=<1|3>

with ``X-Platform`` / ``X-Release-Channel`` headers. The YAML response has a
``version`` plus a ``files`` list (AppImage, deb, rpm, pkg.tar.zst). Stable is
channel 1, preview is 3.
"""

import os
import urllib.parse

from appship.api import HOST_ARCH, AppShipError, Update, http_request, parse_yaml_manifest

NAME = "zcode"
DESCRIPTION = "ZCode（Z.ai 桌面端）— 官方 Electron manifest 更新检测"
API_VERSION = 1

_MANIFEST = "https://zcode.z.ai/api/v1/releases/electron/manifest"
_PLATFORMS = {"x86_64": "linux-x86_64", "aarch64": "linux-aarch64"}
_CHANNELS = {"stable": "1", "preview": "3"}
_ACCEPT = "application/x-yaml,text/yaml,text/plain,*/*"


def _is_zcode_name(name):
    return (name or "").strip().lower() == "zcode"


def match(app):
    return app.id == "zcode" or (app.kind == "appimage" and _is_zcode_name(app.name))


def match_file(path, info):
    if info.get("kind") != "appimage":
        return False
    meta = info.get("meta") or {}
    return _is_zcode_name(meta.get("app_name") or os.path.basename(path))


def app_id(meta):
    return "zcode"


def _pick_appimage(files, platform):
    paths = [u for u in files if urllib.parse.urlsplit(u).path.lower().endswith(".appimage")]
    if not paths:
        return ""
    return next((u for u in paths if f"/{platform}/" in urllib.parse.urlsplit(u).path), paths[0])


def check(app):
    local = app.version
    platform = _PLATFORMS.get(HOST_ARCH)
    if not platform:
        return Update.none(f"ZCode 暂时没有 {HOST_ARCH} 的更新渠道", local=local)

    channel = _CHANNELS["stable"]
    query = urllib.parse.urlencode({"platform": platform, "channel": channel})
    status, body, _ = http_request(
        f"{_MANIFEST}?{query}",
        headers={"Accept": _ACCEPT, "X-Platform": platform, "X-Release-Channel": channel},
        limit=256 * 1024,
    )
    if status == 404 or not body.strip():
        raise AppShipError(f"ZCode 更新接口没有返回 manifest（HTTP {status}）")

    info = parse_yaml_manifest(body.decode("utf-8", "replace"))
    remote = str(info.get("version") or "").strip()
    if not remote:
        raise AppShipError("ZCode 更新 manifest 里没有版本号")

    files = info.get("files") or {}
    url = _pick_appimage(files, platform)
    if not url:
        raise AppShipError("ZCode 更新 manifest 中没有 AppImage 文件")
    if not url.startswith("https://"):
        raise AppShipError("ZCode 更新 manifest 返回了非 https 下载地址")

    filename = os.path.basename(urllib.parse.unquote(urllib.parse.urlsplit(url).path))
    return Update.compare(
        local,
        remote,
        download_url=url,
        filename=filename,
        checksums={"sha512": files.get(url, "")},
        source="ZCode 更新接口",
        kind="appimage",
    )
