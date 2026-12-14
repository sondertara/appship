import http.client

import pytest

from appship import checks, util
from appship.registry import App
from appship.util import AppShipError, GitHubRateLimitError


def test_electron_generic_uses_arch_channel(monkeypatch):
    seen = {}

    def fake_request(url, headers=None, timeout=20, limit=None, method="GET"):
        seen["url"] = url
        body = (
            "version: 1.2.0\n"
            "files:\n"
            "  - url: https://example.test/App.AppImage\n"
            "    sha512: abc123\n"
            "    size: 10\n"
            "path: https://example.test/App.AppImage\n"
            "sha512: abc123\n"
        ).encode()
        return 200, body, {}

    monkeypatch.setattr(checks, "http_request", fake_request)
    update = checks.electron_generic("https://example.test/manifest/", "1.1.0", channel="latest-x64")
    assert seen["url"] == "https://example.test/manifest/latest-x64-linux.yml"
    assert update.status == "update"
    assert update.remote == "1.2.0"
    assert update.download_url == "https://example.test/App.AppImage"
    assert update.filename == "App.AppImage"
    assert update.checksums == {"sha512": "abc123"}
    assert update.kind == "appimage"


def test_electron_generic_rejects_empty_manifest(monkeypatch):
    monkeypatch.setattr(checks, "http_request", lambda *a, **k: (404, b"", {}))
    with pytest.raises(AppShipError):
        checks.electron_generic("https://example.test/manifest/", "1.1.0")


def test_electron_generic_prefers_files_url_over_relative_path(monkeypatch):
    def fake_request(url, headers=None, timeout=20, limit=None, method="GET"):
        body = (
            "version: 2.30.0\n"
            "files:\n"
            "  - url: https://storage.example.test/bucket/2.30.0/linux-x64/Antigravity.AppImage\n"
            "    sha512: sha-appimage\n"
            "  - url: https://storage.example.test/bucket/2.30.0/linux-x64/Antigravity.deb\n"
            "    sha512: sha-deb\n"
            "path: Antigravity.AppImage\n"
            "sha512: sha-appimage\n"
        ).encode()
        return 200, body, {}

    monkeypatch.setattr(checks, "http_request", fake_request)
    update = checks.electron_generic("https://updater.example.test/manifest/", "2.28.2", channel="latest-x64")
    assert update.status == "update"
    assert update.remote == "2.30.0"
    assert update.download_url == "https://storage.example.test/bucket/2.30.0/linux-x64/Antigravity.AppImage"
    assert update.filename == "Antigravity.AppImage"
    assert update.checksums == {"sha512": "sha-appimage"}


class _NoPlugins:
    def for_app(self, app):
        return None


def test_check_app_reports_transport_error(monkeypatch, tmp_path):
    exe = tmp_path / "Demo.AppImage"
    exe.write_bytes(b"")
    app = App(
        "demo",
        {
            "kind": "appimage",
            "version": "1.0.0",
            "exec_path": str(exe),
            "update_source": {"type": "github", "repo": "demo/app"},
            "source_pinned": True,
        },
    )
    monkeypatch.setattr(
        checks, "resolve_source", lambda src, app: (_ for _ in ()).throw(ConnectionResetError("reset by peer"))
    )
    checker = checks.UpdateChecker(registry=None, plugins=_NoPlugins())
    res, cache = checker.check_app(app)
    assert res.status == "error"
    assert "reset by peer" in res.detail
    assert res.local == "1.0.0"
    assert cache is None


@pytest.mark.parametrize(
    "exc",
    [ConnectionResetError(104, "Connection reset by peer"), http.client.IncompleteRead(b"partial")],
)
def test_http_request_wraps_transport_read_error(monkeypatch, exc):
    class BrokenResponse:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://example.test/data"

        def read(self, n=None):
            raise exc

    monkeypatch.setattr(util.urllib.request, "urlopen", lambda *a, **k: BrokenResponse())
    with pytest.raises(AppShipError, match="网络请求失败"):
        util.http_request("https://example.test/data")


def test_read_member_rejects_option_and_traversal_names(monkeypatch):
    from appship import appimage

    def fail(*args, **kwargs):
        raise AssertionError("7z must not be invoked for unsafe member names")

    monkeypatch.setattr(appimage.subprocess, "Popen", fail)
    assert appimage.read_member("/nonexistent", "-switch") == b""
    assert appimage.read_member("/nonexistent", "../etc/passwd") == b""
    assert appimage.read_member("/nonexistent", "/etc/passwd") == b""


def _expanded_assets_html(repo, tag, filename, digest):
    return (
        '<ul><li class="Box-row">'
        f'<a href="/{repo}/releases/download/{tag}/{filename}"><span>{filename}</span></a>'
        f'<clipboard-copy value="{digest}"></clipboard-copy>'
        "</li></ul>"
    ).encode()


def test_github_release_without_token_uses_web_latest_and_expanded_assets(monkeypatch):
    digest = "sha256:" + "a" * 64
    monkeypatch.setattr(checks, "github_token", lambda: "")
    monkeypatch.setattr(
        checks, "http_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("API must not be called"))
    )
    monkeypatch.setattr(checks, "http_final_url", lambda url: (200, "https://github.com/owner/app/releases/tag/v2.0.0"))
    monkeypatch.setattr(
        checks,
        "http_request",
        lambda url, **k: (200, _expanded_assets_html("owner/app", "v2.0.0", "App-2.0.0-x86_64.AppImage", digest), {}),
    )
    update = checks.github_release("owner/app", "1.0.0")
    assert update.status == "update"
    assert update.remote == "2.0.0"
    assert update.filename == "App-2.0.0-x86_64.AppImage"
    assert update.download_url == "https://github.com/owner/app/releases/download/v2.0.0/App-2.0.0-x86_64.AppImage"
    assert update.checksums == {"sha256": "a" * 64}


def test_github_release_with_token_falls_back_to_web_on_rate_limit(monkeypatch):
    digest = "sha256:" + "b" * 64
    monkeypatch.setattr(checks, "github_token", lambda: "tok123")
    monkeypatch.setattr(
        checks, "http_json", lambda *a, **k: (_ for _ in ()).throw(GitHubRateLimitError("rate limited"))
    )
    monkeypatch.setattr(checks, "http_final_url", lambda url: (200, "https://github.com/owner/app/releases/tag/v1.5.0"))
    monkeypatch.setattr(
        checks,
        "http_request",
        lambda url, **k: (200, _expanded_assets_html("owner/app", "v1.5.0", "App-1.5.0-x86_64.AppImage", digest), {}),
    )
    update = checks.github_release("owner/app", "1.4.0")
    assert update.status == "update"
    assert update.remote == "1.5.0"
    assert update.checksums == {"sha256": "b" * 64}


def test_github_release_prerelease_web_uses_atom_feed(monkeypatch):
    digest = "sha256:" + "c" * 64
    atom_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<entry>"
        "<id>tag:github.com,2008:Repository/1/v0.2.2rc4</id>"
        '<link rel="alternate" href="https://github.com/ffyfox/dsh-desktop-linux/releases/tag/v0.2.2rc4"/>'
        "</entry>"
        "<entry>"
        "<id>tag:github.com,2008:Repository/1/v0.2.2rc5</id>"
        '<link rel="alternate" href="https://github.com/ffyfox/dsh-desktop-linux/releases/tag/v0.2.2rc5"/>'
        "</entry>"
        "</feed>"
    ).encode()
    monkeypatch.setattr(checks, "github_token", lambda: "")

    def fake_request(url, **kwargs):
        if url.endswith("/releases.atom"):
            return 200, atom_xml, {}
        if url.endswith("/expanded_assets/v0.2.2rc5"):
            return (
                200,
                _expanded_assets_html(
                    "ffyfox/dsh-desktop-linux",
                    "v0.2.2rc5",
                    "deepseek-harness-0.2.2-rc.5-linux-x86_64-unsigned.AppImage",
                    digest,
                ),
                {},
            )
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(checks, "http_request", fake_request)
    update = checks.github_release("ffyfox/dsh-desktop-linux", "0.2.2rc3")
    assert update.status == "update"
    assert update.remote == "0.2.2rc5"
    assert update.checksums == {"sha256": "c" * 64}


def test_github_release_web_only_prereleases_falls_back_from_latest(monkeypatch):
    digest = "sha256:" + "d" * 64
    atom_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        "<entry>"
        '<link rel="alternate" href="https://github.com/owner/preonly/releases/tag/v0.5.0-beta.1"/>'
        "</entry>"
        "</feed>"
    ).encode()
    monkeypatch.setattr(checks, "github_token", lambda: "")
    monkeypatch.setattr(checks, "http_final_url", lambda url: (200, "https://github.com/owner/preonly/releases"))

    def fake_request(url, **kwargs):
        if url.endswith("/releases.atom"):
            return 200, atom_xml, {}
        if url.endswith("/expanded_assets/v0.5.0-beta.1"):
            return (
                200,
                _expanded_assets_html("owner/preonly", "v0.5.0-beta.1", "PreOnly-0.5.0-beta.1-x86_64.AppImage", digest),
                {},
            )
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(checks, "http_request", fake_request)
    update = checks.github_release("owner/preonly", "0.4.0")
    assert update.status == "update"
    assert update.remote == "0.5.0-beta.1"


def test_github_release_web_404_raises_not_found(monkeypatch):
    monkeypatch.setattr(checks, "github_token", lambda: "")
    monkeypatch.setattr(checks, "http_final_url", lambda url: (404, "https://github.com/owner/missing/releases/latest"))
    with pytest.raises(AppShipError, match="找不到仓库"):
        checks.github_release("owner/missing", "1.0.0")


def test_github_release_falls_back_to_sha256sums_manifest(monkeypatch):
    sha = "e" * 64
    monkeypatch.setattr(checks, "github_token", lambda: "tok")
    monkeypatch.setattr(
        checks,
        "http_json",
        lambda *a, **k: (
            200,
            [
                {
                    "tag_name": "v1.2.0",
                    "prerelease": False,
                    "draft": False,
                    "assets": [
                        {
                            "name": "Demo-1.2.0.AppImage",
                            "browser_download_url": "https://github.com/o/r/releases/download/v1.2.0/Demo-1.2.0.AppImage",
                        },
                        {
                            "name": "SHA256SUMS-desktop.txt",
                            "browser_download_url": "https://github.com/o/r/releases/download/v1.2.0/SHA256SUMS-desktop.txt",
                        },
                    ],
                }
            ],
        ),
    )
    monkeypatch.setattr(
        checks,
        "http_request",
        lambda url, **k: (
            (200, f"{sha}  Demo-1.2.0.AppImage\n".encode(), {})
            if url.endswith("SHA256SUMS-desktop.txt")
            else (404, b"", {})
        ),
    )
    update = checks.github_release("o/r", "1.0.0")
    assert update.status == "update"
    assert update.checksums == {"sha256": sha}


def test_github_release_falls_back_to_sidecar_sha256(monkeypatch):
    sha = "f" * 64
    monkeypatch.setattr(checks, "github_token", lambda: "tok")
    monkeypatch.setattr(
        checks,
        "http_json",
        lambda *a, **k: (
            200,
            [
                {
                    "tag_name": "v2.0.0",
                    "prerelease": False,
                    "draft": False,
                    "assets": [
                        {
                            "name": "Demo-2.0.0.AppImage",
                            "browser_download_url": "https://github.com/o/r/releases/download/v2.0.0/Demo-2.0.0.AppImage",
                        },
                        {
                            "name": "Demo-2.0.0.AppImage.sha256",
                            "browser_download_url": "https://github.com/o/r/releases/download/v2.0.0/Demo-2.0.0.AppImage.sha256",
                        },
                    ],
                }
            ],
        ),
    )
    monkeypatch.setattr(
        checks,
        "http_request",
        lambda url, **k: (200, f"{sha}\n".encode(), {}) if url.endswith(".sha256") else (404, b"", {}),
    )
    update = checks.github_release("o/r", "1.0.0")
    assert update.status == "update"
    assert update.checksums == {"sha256": sha}
