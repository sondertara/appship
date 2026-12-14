import io
import subprocess
import urllib.error

import pytest

from appship import util
from appship.util import AppShipError, GitHubRateLimitError


def test_download_wraps_body_read_error(monkeypatch, tmp_path):
    class BrokenResponse:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://example.test/x.AppImage"

        def read(self, n=None):
            raise ConnectionResetError(104, "Connection reset by peer")

    monkeypatch.setattr(util.urllib.request, "urlopen", lambda *a, **k: BrokenResponse())
    with pytest.raises(AppShipError, match="下载失败"):
        util.download("https://example.test/x.AppImage", str(tmp_path))
    assert not list(tmp_path.glob("*.part"))


def test_github_token_env_precedence_and_gh_cli_cache(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(util, "_gh_cli_token_cache", util._GH_CLI_TOKEN_UNSET)

    calls = []
    monkeypatch.setattr(util.shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="cli_tok_abc\n", stderr="")

    monkeypatch.setattr(util.subprocess, "run", fake_run)
    assert util.github_token() == "cli_tok_abc"
    assert util.github_token() == "cli_tok_abc"
    assert len(calls) == 1

    monkeypatch.setenv("GH_TOKEN", "gh_env_tok")
    assert util.github_token() == "gh_env_tok"
    monkeypatch.setenv("GITHUB_TOKEN", "github_env_tok")
    assert util.github_token() == "github_env_tok"


@pytest.mark.parametrize(
    ("code", "headers", "body", "token", "expect_rate_limit"),
    [
        (403, {"X-RateLimit-Remaining": "0"}, b'{"message":"API rate limit exceeded"}', "", True),
        (429, {}, b"too many requests", "tok", True),
        (403, {"X-RateLimit-Remaining": "4999"}, b'{"message":"Resource not accessible"}', "tok", False),
    ],
)
def test_http_request_github_rate_limit_detection(monkeypatch, code, headers, body, token, expect_rate_limit):
    monkeypatch.setattr(util, "github_token", lambda: token)

    def fake_urlopen(*args, **kwargs):
        raise urllib.error.HTTPError(
            "https://api.github.com/repos/o/r/releases",
            code,
            "Error",
            headers,
            io.BytesIO(body),
        )

    monkeypatch.setattr(util.urllib.request, "urlopen", fake_urlopen)
    expected = GitHubRateLimitError if expect_rate_limit else AppShipError
    with pytest.raises(expected) as exc_info:
        util.http_request("https://api.github.com/repos/o/r/releases")
    if not expect_rate_limit:
        assert not isinstance(exc_info.value, GitHubRateLimitError)


def test_http_request_retries_once_on_transient_error(monkeypatch):
    class OkResponse:
        status = 200
        headers = {"Content-Type": "text/plain"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://example.test/ok"

        def read(self, n=None):
            return b"ok"

    attempts = 0

    def flaky_urlopen(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionResetError(104, "Connection reset by peer")
        return OkResponse()

    monkeypatch.setattr(util.urllib.request, "urlopen", flaky_urlopen)
    status, body, _ = util.http_request("https://example.test/ok")
    assert status == 200
    assert body == b"ok"
    assert attempts == 2


def test_http_final_url_returns_redirect_target(monkeypatch):
    class HeadResponse:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://github.com/o/r/releases/tag/v1.2.3"

    monkeypatch.setattr(util.urllib.request, "urlopen", lambda *a, **k: HeadResponse())
    assert util.http_final_url("https://github.com/o/r/releases/latest") == (
        200,
        "https://github.com/o/r/releases/tag/v1.2.3",
    )


def test_download_resumes_with_range_and_verifies_sha256(monkeypatch, tmp_path):
    import hashlib

    payload = b"hello-part1-" + b"world-part2"
    expected_sha = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(util, "_DOWNLOAD_RETRY_DELAY", 0)
    seen_ranges = []

    class ChunkedResponse:
        def __init__(self, chunks, status=200, headers=None, fail_after=False):
            self._chunks = list(chunks)
            self.status = status
            self.headers = headers or {}
            self._fail_after = fail_after

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://example.test/demo.AppImage"

        def read(self, n=None):
            if self._chunks:
                return self._chunks.pop(0)
            if self._fail_after:
                raise ConnectionResetError(104, "reset mid-stream")
            return b""

    def fake_urlopen(req, timeout=60):
        rng = req.headers.get("Range")
        seen_ranges.append(rng)
        if rng is None:
            return ChunkedResponse(
                [payload[:12]], status=200, headers={"Content-Length": str(len(payload))}, fail_after=True
            )
        assert rng == "bytes=12-"
        return ChunkedResponse(
            [payload[12:]],
            status=206,
            headers={
                "Content-Length": str(len(payload) - 12),
                "Content-Range": f"bytes 12-{len(payload) - 1}/{len(payload)}",
            },
        )

    monkeypatch.setattr(util.urllib.request, "urlopen", fake_urlopen)
    dest = util.download(
        "https://example.test/demo.AppImage",
        str(tmp_path),
        checksums={"sha256": expected_sha},
    )
    assert seen_ranges == [None, "bytes=12-"]
    assert open(dest, "rb").read() == payload
    assert not list(tmp_path.glob("*.part"))


def test_download_restarts_cleanly_when_server_ignores_range(monkeypatch, tmp_path):
    import hashlib

    payload = b"full-payload-bytes"
    expected_sha = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(util, "_DOWNLOAD_RETRY_DELAY", 0)
    attempt = 0

    class Resp:
        def __init__(self, chunks, status, headers, fail=False):
            self._chunks = list(chunks)
            self.status = status
            self.headers = headers
            self._fail = fail

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self):
            return "https://example.test/demo.AppImage"

        def read(self, n=None):
            if self._chunks:
                return self._chunks.pop(0)
            if self._fail:
                raise ConnectionResetError(104, "reset")
            return b""

    def fake_urlopen(req, timeout=60):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return Resp([payload[:5]], 200, {"Content-Length": str(len(payload))}, fail=True)
        return Resp([payload], 200, {"Content-Length": str(len(payload))})

    monkeypatch.setattr(util.urllib.request, "urlopen", fake_urlopen)
    dest = util.download(
        "https://example.test/demo.AppImage",
        str(tmp_path),
        checksums={"sha256": expected_sha},
    )
    assert attempt == 2
    assert open(dest, "rb").read() == payload
