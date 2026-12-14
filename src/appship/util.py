"""Small helpers: terminal formatting, prompts, version handling, HTTP and downloads."""

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

try:
    from packaging.version import InvalidVersion
    from packaging.version import parse as _pkg_parse
except ImportError:  # pragma: no cover - packaging is optional
    _pkg_parse = None
    InvalidVersion = Exception

from .config import FOREIGN_ARCH_RE, HOST_ARCH_RE


class AppShipError(RuntimeError):
    """Expected failure with a user-facing message."""


class GitHubRateLimitError(AppShipError):
    """GitHub API rate limit exceeded."""


# ==============================================================================
# Terminal output
# ==============================================================================
def display_width(s):
    """Terminal display width of a string, counting CJK characters as two columns."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in str(s))


def pad(s, width):
    s = str(s)
    return s + " " * max(0, width - display_width(s))


def format_size(size_bytes):
    if not size_bytes or size_bytes <= 0:
        return "0 B"
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024.0


def path_size(path):
    """Total size in bytes of a file or directory (symlinks are not followed)."""
    if not os.path.exists(path) or os.path.islink(path):
        return 0
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def confirm(msg, default=True, auto_yes=False):
    """Interactive yes/no prompt; non-interactive shells get the default."""
    if auto_yes:
        return True
    if not sys.stdin.isatty():
        return default
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        ans = input(f"{msg} {suffix}: ").strip().lower()
    except (KeyboardInterrupt, EOFError):
        print()
        return False
    if not ans:
        return default
    return ans in ("y", "yes")


# ==============================================================================
# Versions
# ==============================================================================
_BUILD_SUFFIX_RE = re.compile(
    r"[-_.](?:linux|gnu|glibc|musl|appimage|unsigned|signed|portable|static|noarch|any|"
    r"x86[-_]?64|amd64|x64|arm64|aarch64|armv7l|armhf|i386|i686)$",
    re.I,
)


def clean_version(raw):
    """Normalise a version string: strip a leading 'v' and trailing OS/arch/build suffixes."""
    if not raw:
        return "unknown"
    v = str(raw).strip()
    v = re.sub(r"^(?:version|ver)[\s:=]*", "", v, flags=re.I)
    if len(v) > 1 and v[0] in "vV" and v[1].isdigit():
        v = v[1:]
    # Release files append these in varying order after the actual version, e.g.
    # "0.2.3-alpha.3-linux-x86_64-unsigned" -> "0.2.3-alpha.3".
    while True:
        stripped = _BUILD_SUFFIX_RE.sub("", v)
        if stripped == v:
            break
        v = stripped
    return v.strip("-_. ") or "unknown"


def version_from_tag(tag):
    """Pull a version out of a git tag such as 'v1.2.3', 'app-v1.2.3' or 'v2026-10-13'."""
    if not tag:
        return "unknown"
    m = re.search(r"(\d+(?:[.\-]\d+)+(?:[-.+]?[A-Za-z][\w.]*)?)", str(tag))
    if not m:
        return "unknown"
    v = m.group(1)
    # Date tags (2026-10-13) are dotted versions written with dashes.
    if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", v):
        v = ".".join(str(int(p)) for p in v.split("-"))
    return clean_version(v)


def version_from_filename(filename):
    """Pull a version out of a release file name or URL."""
    if not filename:
        return "unknown"
    base = os.path.basename(str(filename).split("?", 1)[0].split("#", 1)[0])
    base = re.sub(r"(?i)\.(zsync|appimage|deb|rpm|tar\.gz|zip)$", "", base)
    base = re.sub(r"(?i)\.(zsync|appimage)$", "", base)
    m = re.match(r"^(.*?)[-_]v?(\d+\.\d+.*)$", base)
    if not m:
        return "unknown"
    return clean_version(m.group(2))


def _canonical_date_version(v):
    """'2026.09.24' and '2026.9.24' should compare equal."""
    if re.fullmatch(r"\d{4}\.\d{1,2}\.\d{1,2}", v):
        return ".".join(str(int(p)) for p in v.split("."))
    return v


_PRE_RELEASE_RANK = {
    "dev": 0,
    "nightly": 0,
    "canary": 0,
    "insider": 0,
    "alpha": 1,
    "a": 1,
    "beta": 2,
    "b": 2,
    "rc": 3,
    "c": 3,
    "pre": 3,
    "preview": 3,
}


def _fallback_version_key(v):
    """PEP 440-ish key used when `packaging` is unavailable (e.g. inside appship.pyz)."""
    release, pre = [], []
    for token in re.findall(r"\d+|[A-Za-z]+", v):
        if token.isdigit() and not pre:
            release.append(int(token))
        elif token.isdigit():
            pre.append((1, 0, int(token)))
        else:
            low = token.lower()
            pre.append((0, _PRE_RELEASE_RANK.get(low, 4), low))
    return tuple(release), (0, tuple(pre)) if pre else (1, ())


def compare_versions(v1, v2):
    """Return 1 / 0 / -1. 'unknown' always sorts lowest."""
    v1 = _canonical_date_version(clean_version(v1)) if v1 else "unknown"
    v2 = _canonical_date_version(clean_version(v2)) if v2 else "unknown"
    if v1 == v2:
        return 0
    if v1 == "unknown":
        return -1
    if v2 == "unknown":
        return 1
    if _pkg_parse is not None:
        try:
            p1, p2 = _pkg_parse(v1), _pkg_parse(v2)
            return (p1 > p2) - (p1 < p2)
        except (InvalidVersion, TypeError):
            pass

    r1, pre1 = _fallback_version_key(v1)
    r2, pre2 = _fallback_version_key(v2)
    # "1.2" and "1.2.0" are the same release, as in PEP 440.
    width = max(len(r1), len(r2))
    key1 = (r1 + (0,) * (width - len(r1)), pre1)
    key2 = (r2 + (0,) * (width - len(r2)), pre2)
    return (key1 > key2) - (key1 < key2)


def is_prerelease_version(v):
    return bool(re.search(r"(?i)(alpha|beta|rc|dev|nightly|preview|canary|insider)", v or ""))


# ==============================================================================
# Release asset selection
# ==============================================================================
def asset_matches_host(name, ext):
    """True when a release asset is a `ext` file usable on this host's architecture."""
    low = name.lower()
    if not low.endswith(ext.lower()):
        return False
    if HOST_ARCH_RE.search(low):
        return True
    return not FOREIGN_ARCH_RE.search(low)


def pick_asset(names, ext, hint=""):
    """Pick the best asset name for this host. `hint` is e.g. the currently installed file name."""
    cands = [n for n in names if asset_matches_host(n, ext)]
    if not cands:
        return None

    def score(n):
        low = n.lower()
        s = 0
        if HOST_ARCH_RE.search(low):
            s += 10
        if hint:
            stem = re.split(r"[-_]v?\d", hint.lower(), 1)[0]
            if stem and low.startswith(stem):
                s += 5
        return s

    return max(cands, key=score)


# ==============================================================================
# HTTP
# ==============================================================================
_GH_CLI_TOKEN_UNSET = object()
_gh_cli_token_cache = _GH_CLI_TOKEN_UNSET
_gh_cli_token_lock = threading.Lock()


def _gh_cli_token():
    """Return cached token from `gh auth token` if `gh` is installed and signed in."""
    global _gh_cli_token_cache
    with _gh_cli_token_lock:
        if _gh_cli_token_cache is not _GH_CLI_TOKEN_UNSET:
            return _gh_cli_token_cache
        gh = shutil.which("gh")
        token = ""
        if gh:
            try:
                res = subprocess.run(
                    [gh, "auth", "token"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if res.returncode == 0 and res.stdout.strip():
                    token = res.stdout.strip().splitlines()[0].strip()
            except (OSError, subprocess.SubprocessError):
                token = ""
        _gh_cli_token_cache = token
        return token


def github_token():
    """Resolve a GitHub token from env vars or `gh auth token`."""
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip() or _gh_cli_token()


def _is_github_rate_limit(exc, hdrs_lower, has_auth):
    if exc.code == 429:
        return True
    if hdrs_lower.get("x-ratelimit-remaining", "").strip() == "0" or "retry-after" in hdrs_lower:
        return True
    body_low = ""
    if getattr(exc, "fp", None) is not None:
        try:
            body_low = exc.read(4096).decode("utf-8", "replace").lower()
        except (OSError, http.client.HTTPException):
            body_low = ""
    if "rate limit" in body_low:
        return True
    return not has_auth and not body_low and "x-ratelimit-remaining" not in hdrs_lower


def _http_send(url, headers=None, timeout=20, limit=None, method="GET"):
    """HTTPS request returning (status, final_url, body_bytes, response_headers)."""
    if not isinstance(url, str) or not url.startswith("https://"):
        raise AppShipError(f"不是 https 地址: {url}")
    hdrs = {"User-Agent": "appship"}
    host = urllib.parse.urlparse(url).hostname or ""
    token = github_token() if host == "api.github.com" else ""
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if headers:
        hdrs.update(headers)

    attempts = 2 if method in ("GET", "HEAD") else 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                if not final_url.startswith("https://"):
                    raise AppShipError("请求被重定向到非 https 地址")
                body = b"" if method == "HEAD" else (resp.read(limit) if limit else resp.read())
                return getattr(resp, "status", 200), final_url, body, dict(resp.headers.items())
        except urllib.error.HTTPError as exc:
            if exc.code in (204, 304, 404):
                final_url = exc.geturl() or url
                return exc.code, final_url, b"", dict(exc.headers.items()) if exc.headers else {}
            if host == "api.github.com" and exc.code in (403, 429):
                hdrs_lower = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                if _is_github_rate_limit(exc, hdrs_lower, has_auth=bool(token or "Authorization" in hdrs)):
                    raise GitHubRateLimitError(
                        "GitHub API 被限流（可设置 GITHUB_TOKEN 环境变量，或执行 gh auth login）"
                    ) from exc
            raise AppShipError(f"HTTP {exc.code}: {url}") from exc
        except urllib.error.URLError as exc:
            if attempt + 1 < attempts:
                continue
            raise AppShipError(f"网络请求失败: {exc.reason}") from exc
        except TimeoutError as exc:
            if attempt + 1 < attempts:
                continue
            raise AppShipError("网络请求超时") from exc
        except (OSError, http.client.HTTPException) as exc:  # e.g. reset during resp.read()
            if attempt + 1 < attempts:
                continue
            raise AppShipError(f"网络请求失败: {exc}") from exc


def http_request(url, headers=None, timeout=20, limit=None, method="GET"):
    """HTTPS request. Returns (status, body_bytes, response_headers). 204/304/404 do not raise."""
    status, _final_url, body, resp_headers = _http_send(
        url, headers=headers, timeout=timeout, limit=limit, method=method
    )
    return status, body, resp_headers


def http_final_url(url, timeout=20):
    """Resolve redirects via HEAD; returns (status, final_url)."""
    status, final_url, _body, _headers = _http_send(url, timeout=timeout, method="HEAD")
    return status, final_url


def http_json(url, headers=None, timeout=20):
    """GET and decode JSON. Returns (status, data) where data is None for 204/404."""
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    status, body, _ = http_request(url, headers=hdrs, timeout=timeout)
    if status in (204, 404) or not body.strip():
        return status, None
    try:
        return status, json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppShipError(f"返回的不是 JSON: {url}") from exc


def http_head(url, timeout=20):
    """HEAD request; returns lower-cased response headers (empty dict on 404)."""
    status, _, headers = http_request(url, timeout=timeout, method="HEAD")
    if status == 404:
        return {}
    return {k.lower(): v for k, v in headers.items()}


# ==============================================================================
# Downloads & checksums
# ==============================================================================
def normalise_digest(algo, value):
    """Accept hex or base64 digests (electron-builder uses base64 sha512); return lower hex."""
    value = (value or "").strip()
    if ":" in value and value.split(":", 1)[0].lower() in ("sha256", "sha512", "md5"):
        value = value.split(":", 1)[1]
    if not value:
        return ""
    if re.fullmatch(r"[0-9a-fA-F]+", value):
        return value.lower()
    try:
        return base64.b64decode(value, validate=True).hex()
    except ValueError:
        return ""


def file_digest(path, algo="sha256"):
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_DOWNLOAD_RETRY_DELAY = 0.25
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.I)


def _header_value(headers, name):
    if not headers:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val)
    target = name.lower()
    for k, v in getattr(headers, "items", lambda: ())():
        if str(k).lower() == target:
            return str(v)
    return ""


def _parse_content_range(value):
    m = _CONTENT_RANGE_RE.match((value or "").strip())
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    total = int(m.group(3)) if m.group(3) != "*" else 0
    return start, end, total


def download(url, dest_dir, filename=None, checksums=None, retries=3):
    """Download `url` into dest_dir via a .part file with retries, Range resume and checksum verification."""
    if not isinstance(url, str) or not url.startswith("https://"):
        raise AppShipError("下载地址不是 https")
    name = filename or os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(url).path)) or "download"
    name = re.sub(r"[^\w.+\-]", "_", name)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, name)
    part = f"{dest}.{os.getpid()}.part"

    wanted = {a: normalise_digest(a, v) for a, v in (checksums or {}).items() if v}
    wanted = {a: v for a, v in wanted.items() if v}
    attempts = max(1, int(retries))
    tty = sys.stdout.isatty()
    printed_progress = False

    try:
        for attempt in range(attempts):
            existing = os.path.getsize(part) if os.path.exists(part) else 0
            hdrs = {"User-Agent": "appship"}
            if existing > 0:
                hdrs["Range"] = f"bytes={existing}-"
            req = urllib.request.Request(url, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    if not resp.geturl().startswith("https://"):
                        raise AppShipError("下载被重定向到非 https 地址")
                    status = getattr(resp, "status", 200)
                    content_len = int(_header_value(resp.headers, "Content-Length") or 0)
                    resuming = False
                    total = content_len
                    if existing > 0 and status == 206:
                        cr = _parse_content_range(_header_value(resp.headers, "Content-Range"))
                        if cr is not None and cr[0] != existing:
                            _remove_quietly(part)
                            raise OSError(f"Content-Range 起始偏移不匹配 ({cr[0]} != {existing})")
                        resuming = True
                        if cr is not None and cr[2]:
                            total = cr[2]
                        elif content_len:
                            total = existing + content_len
                    mode = "ab" if resuming else "wb"
                    done = existing if resuming else 0
                    last_pct = -1
                    with open(part, mode) as out:
                        while True:
                            chunk = resp.read(1 << 20)
                            if not chunk:
                                break
                            out.write(chunk)
                            done += len(chunk)
                            pct = done * 100 // total if total else -1
                            if tty and pct != last_pct:
                                tail = f" / {format_size(total)}" if total else ""
                                head = f"{pct:3d}% " if total else ""
                                print(f"\r   ⬇ {head}{format_size(done)}{tail}   ", end="", flush=True)
                                printed_progress = True
                                last_pct = pct
                    if total > 0 and done < total:
                        raise http.client.IncompleteRead(b"", total - done)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 416 and existing > 0 and attempt + 1 < attempts:
                    _remove_quietly(part)
                    continue
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                    if _DOWNLOAD_RETRY_DELAY:
                        time.sleep(_DOWNLOAD_RETRY_DELAY * (attempt + 1))
                    continue
                raise AppShipError(f"下载失败: HTTP {exc.code}") from exc
            except urllib.error.URLError as exc:
                if attempt + 1 < attempts:
                    if _DOWNLOAD_RETRY_DELAY:
                        time.sleep(_DOWNLOAD_RETRY_DELAY * (attempt + 1))
                    continue
                raise AppShipError(f"下载失败: {getattr(exc, 'reason', exc)}") from exc
            except (OSError, http.client.HTTPException) as exc:
                if attempt + 1 < attempts:
                    if _DOWNLOAD_RETRY_DELAY:
                        time.sleep(_DOWNLOAD_RETRY_DELAY * (attempt + 1))
                    continue
                raise AppShipError(f"下载失败: {exc}") from exc

        if printed_progress:
            print()
        for algo, expect in wanted.items():
            got = file_digest(part, algo)
            if got != expect:
                raise AppShipError(f"{algo} 校验失败 (期望 {expect[:16]}…, 实际 {got[:16]}…)")
    except BaseException:
        if printed_progress:
            print()
        _remove_quietly(part)
        raise
    os.replace(part, dest)
    if wanted:
        print(f"   🔐 校验通过: {', '.join(sorted(wanted))}")
    return dest


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass
