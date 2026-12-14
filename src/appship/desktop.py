"""Desktop integration (.desktop entries, icon/menu caches, notifications) and uninstall footprint discovery."""

import glob
import os
import re
import shlex
import shutil
import stat
import subprocess
import time

from .config import APPLICATIONS_DIR, HOME, ICONS_DIR, LOCAL_DIR, PROTECTED_DIRS
from .util import path_size


def _quiet(cmd):
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def notify(title, message, icon="application-x-executable"):
    if shutil.which("notify-send"):
        _quiet(["notify-send", title, message, "-i", icon or "application-x-executable"])


def refresh_desktop():
    """Refresh the menu database, KDE's sycoca and the user icon cache."""
    _quiet(["update-desktop-database", APPLICATIONS_DIR])
    for tool in ("kbuildsycoca6", "kbuildsycoca5"):
        if shutil.which(tool):
            _quiet([tool])
            break
    if shutil.which("gtk-update-icon-cache"):
        _quiet(["gtk-update-icon-cache", "-f", "-q", "-t", ICONS_DIR])


def _desktop_value(value, default=""):
    """Flatten a value to one line so metadata cannot inject new desktop keys."""
    text = str(value if value not in (None, "") else default)
    return " ".join(text.replace("\x00", " ").splitlines()).strip()


def _exec_quote(path):
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


def write_desktop_entry(meta, target_exec, icon_path, desktop_path):
    os.makedirs(os.path.dirname(desktop_path), exist_ok=True)
    app_name = _desktop_value(meta.get("app_name"), "Application")
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={app_name}",
        f"Comment={_desktop_value(meta.get('comment'), app_name + ' application')}",
        f'Exec="{_exec_quote(target_exec)}" %U',
        f"Icon={_desktop_value(icon_path, 'application-x-executable')}",
        "Terminal=false",
        f"Categories={_desktop_value(meta.get('categories'), 'Utility;')}",
    ]
    if meta.get("wm_class"):
        lines.append(f"StartupWMClass={_desktop_value(meta['wm_class'])}")
    if meta.get("mime_type"):
        lines.append(f"MimeType={_desktop_value(meta['mime_type'])}")
    with open(desktop_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(desktop_path, 0o755)


# ==============================================================================
# Footprints (config / cache / data left behind by an app)
# ==============================================================================
def identity_variants(*raw):
    cands = set()
    for r in raw:
        if not r:
            continue
        r = r.strip()
        compact = re.sub(r"[\s\-_]+", "", r)
        cands.update(
            {
                r,
                r.lower(),
                compact,
                compact.lower(),
                re.sub(r"[\s_]+", "-", r).lower().strip("-"),
                re.sub(r"[\s\-]+", "_", r).lower().strip("_"),
            }
        )
    for c in list(cands):
        if len(c) >= 3 and c.lower() not in PROTECTED_DIRS:
            cands.update({f"{c}-updater", f"{c}_updater", f"@{c}-updater"})
    return {c.strip() for c in cands if len(c.strip()) >= 3 and c.strip().lower() not in PROTECTED_DIRS}


def find_footprints(*identities, extra_dirs=()):
    cands = identity_variants(*identities)
    lower = {c.lower() for c in cands}
    roots = [
        ("配置目录 (Config)", os.path.join(HOME, ".config")),
        ("缓存目录 (Cache)", os.path.join(HOME, ".cache")),
        ("应用数据 (Local Share)", os.path.join(HOME, ".local", "share")),
        ("运行状态 (Local State)", os.path.join(HOME, ".local", "state")),
    ]
    forbidden = {HOME, LOCAL_DIR, APPLICATIONS_DIR, ICONS_DIR}
    results, seen = [], set()

    def add(category, p):
        if p in seen or p in forbidden or not os.path.exists(p):
            return
        seen.add(p)
        results.append({"category": category, "path": p, "size": path_size(p), "is_dir": os.path.isdir(p)})

    for category, root in roots:
        try:
            entries = os.listdir(root)
        except OSError:
            continue
        forbidden.add(root)
        for entry in entries:
            if entry.lower() not in PROTECTED_DIRS and entry.lower() in lower:
                add(category, os.path.join(root, entry))
    home_real = os.path.realpath(HOME)
    for d in extra_dirs:
        expanded = os.path.expanduser(str(d))
        real = os.path.realpath(expanded)
        try:
            inside_home = real != home_real and os.path.commonpath([home_real, real]) == home_real
        except ValueError:
            inside_home = False
        name = os.path.basename(real.rstrip("/")).lower().lstrip(".")
        if inside_home and name and name not in PROTECTED_DIRS:
            add("插件声明的数据目录", expanded)
    return results


# ==============================================================================
# Ownership evidence for footprint candidates
#
# Name matching alone is not ownership: ``~/.local/share/orca`` can belong to
# the GNOME screen reader while the Orca IDE (stablyai/orca) only uses its
# ``~/.config``/``~/.cache`` dirs. Never delete a candidate that another piece
# of software can prove it owns.
# ==============================================================================
_PACKAGE_OWNER_CACHE = {}


def package_owner(path):
    """Installed system package owning ``path`` ('' when unowned/unknown)."""
    key = os.path.realpath(path)
    if key in _PACKAGE_OWNER_CACHE:
        return _PACKAGE_OWNER_CACHE[key]
    owner = ""
    if shutil.which("pacman"):
        try:
            out = subprocess.run(
                ["pacman", "-Qo", key],
                capture_output=True,
                text=True,
                timeout=10,
                env={**os.environ, "LC_ALL": "C"},
            )
        except (OSError, subprocess.SubprocessError):
            out = None
        if out is not None and out.returncode == 0:
            match = re.search(r"\bis owned by (\S+) (\S+)\s*$", out.stdout.strip())
            if match:
                owner = match.group(1)
    _PACKAGE_OWNER_CACHE[key] = owner
    return owner


def _desktop_claims():
    """slug -> [(desktop_path, Exec line)] from installed desktop entries."""
    claims = {}
    seen_dirs = set()
    for directory in (APPLICATIONS_DIR, "/usr/local/share/applications", "/usr/share/applications"):
        if not directory or directory in seen_dirs:
            continue
        seen_dirs.add(directory)
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".desktop"):
                continue
            entry = os.path.join(directory, name)
            try:
                with open(entry, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(65536)
            except OSError:
                continue
            values = {}
            in_main = False
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("["):
                    if values:
                        break  # only the [Desktop Entry] group defines the app
                    in_main = line == "[Desktop Entry]"
                    continue
                if not in_main or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                values.setdefault(key.strip(), value.strip())
            exec_line = values.get("Exec", "")
            slugs = {
                values.get("Name", "").strip().lower(),
                values.get("StartupWMClass", "").strip().lower(),
                os.path.splitext(os.path.basename(values.get("Icon", "")))[0].strip().lower(),
            }
            for slug in slugs - {""}:
                claims.setdefault(slug, []).append((entry, exec_line))
    return claims


def _exec_present(exec_line):
    """True when a desktop entry's Exec program actually exists on this host."""
    try:
        parts = shlex.split(exec_line)
    except ValueError:
        return False
    if not parts:
        return False
    prog = parts[0]
    if os.path.basename(prog) == "env":
        rest = [p for p in parts[1:] if "=" not in p and not p.startswith("-")]
        if not rest:
            return False
        prog = rest[0]
    if prog.startswith("%"):
        return False
    return bool(shutil.which(prog) or (os.path.isabs(prog) and os.path.exists(prog)))


def _foreign_claim(path, exec_real, desktop_real, claims):
    """Installed desktop entry claiming this slug whose Exec is not this app."""
    slug = os.path.basename(path).lower()
    for entry, exec_line in claims.get(slug, ()):
        if not exec_line or not _exec_present(exec_line):
            continue
        if desktop_real and os.path.realpath(entry) == desktop_real:
            continue
        if exec_real and exec_real in exec_line:
            continue
        return entry
    return ""


def newest_mtime(path, limit=20000):
    """Newest mtime in the tree, or None when the walk hits ``limit``."""
    stack = [path]
    newest = None
    visited = 0
    while stack:
        if visited >= limit:
            return None
        current = stack.pop()
        visited += 1
        try:
            st = os.stat(current, follow_symlinks=False)
        except OSError:
            continue
        newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
        if stat.S_ISDIR(st.st_mode):
            try:
                with os.scandir(current) as entries:
                    stack.extend(entry.path for entry in entries)
            except OSError:
                pass
    return newest


def verify_footprints(items, *, preexisting=(), first_installed_ts=None, exec_path="", desktop_path=""):
    """Split candidates into (deletable, skipped-with-reason) using ownership evidence."""
    preexisting_real = {os.path.realpath(str(p)) for p in preexisting if p}
    exec_real = os.path.realpath(exec_path) if exec_path else ""
    desktop_real = os.path.realpath(desktop_path) if desktop_path else ""
    claims = _desktop_claims() if exec_real else {}
    kept, skipped = [], []
    for item in items:
        path = item["path"]
        real = os.path.realpath(path)
        reason = ""
        if real in preexisting_real:
            reason = "安装前已存在（疑似其他软件的同名目录）"
        if not reason:
            owner = package_owner(path)
            if owner:
                reason = f"由系统包 {owner} 管理"
        if not reason and exec_real:
            entry = _foreign_claim(real, exec_real, desktop_real, claims)
            if entry:
                reason = f"被其他桌面项声明: {entry}"
        if not reason and first_installed_ts:
            newest = newest_mtime(real)
            if newest is not None and newest < first_installed_ts:
                reason = "内容早于本应用首次安装记录"
        if reason:
            skipped.append({**item, "reason": reason})
        else:
            kept.append(item)
    return kept, skipped


def find_loose_installers(*names, search_dir=LOCAL_DIR):
    if not os.path.isdir(search_dir):
        return []
    from .registry import sanitize_id

    patterns = set()
    for c in names:
        if c:
            clean = sanitize_id(c)
            if len(clean) >= 3 and clean not in PROTECTED_DIRS:
                patterns.update({clean, c.strip().lower()})
    found = []
    for f in os.listdir(search_dir):
        p = os.path.join(search_dir, f)
        if not os.path.isfile(p) or not re.search(r"\.appimage(\.old)?$", f, re.I):
            continue
        stem = re.sub(r"\.appimage(?:\.old)?$", "", f, flags=re.I).lower()
        if any(stem == pat or stem.startswith(pat + "-") or stem.startswith(pat + "_") for pat in patterns):
            found.append(p)
    return found


def _path_matches(value, needle):
    """True when value is exactly needle or lives under it (real paths)."""
    if not value or not needle:
        return False
    try:
        value_real = os.path.realpath(value)
        needle_real = os.path.realpath(needle)
    except OSError:
        return False
    return value_real == needle_real or value_real.startswith(needle_real.rstrip(os.sep) + os.sep)


def running_pids(exec_path="", exe_prefixes=()):
    """PIDs of this user's processes running the given executable / install prefix."""

    my_pid, my_uid = str(os.getpid()), os.getuid()
    protected = {
        "systemd",
        "cosmic-comp",
        "gnome-shell",
        "kwin",
        "kwin_wayland",
        "plasmashell",
        "sddm",
        "Xwayland",
        "pipewire",
        "wireplumber",
        "dbus-daemon",
        "bash",
        "zsh",
        "fish",
        "python3",
        "python",
    }
    exec_abs = os.path.abspath(exec_path) if exec_path else ""
    needles = [n for n in (exec_abs, *exe_prefixes) if n]
    pids = set()
    for proc_dir in glob.glob("/proc/[0-9]*/"):
        pid = os.path.basename(proc_dir.rstrip("/"))
        if pid == my_pid:
            continue
        try:
            if os.stat(proc_dir).st_uid != my_uid:
                continue
            with open(os.path.join(proc_dir, "comm"), errors="ignore") as f:
                if f.read().strip() in protected:
                    continue
            try:
                exe = os.readlink(os.path.join(proc_dir, "exe"))
            except OSError:
                exe = ""
            with open(os.path.join(proc_dir, "cmdline"), "rb") as f:
                argv = [p.decode(errors="ignore") for p in f.read().split(b"\x00") if p]
            appimage = ""
            try:
                with open(os.path.join(proc_dir, "environ"), "rb") as f:
                    for item in f.read().split(b"\x00"):
                        if item.startswith(b"APPIMAGE="):
                            appimage = item.split(b"=", 1)[1].decode(errors="ignore")
                            break
            except OSError:
                pass
            argv0 = argv[0] if argv and os.path.isabs(argv[0]) else ""
            if any(_path_matches(value, n) for n in needles for value in (exe, argv0, appimage)):
                pids.add(pid)
        except OSError:
            continue
    return sorted(pids, key=int)


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def terminate(pids, timeout=3.0):
    """SIGTERM, wait, then SIGKILL. Returns PIDs still alive."""
    pids = [int(p) for p in pids]
    for pid in pids:
        try:
            os.kill(pid, 15)
        except (OSError, ValueError):
            pass
    deadline = time.time() + timeout
    while time.time() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.1)
    remaining = [pid for pid in pids if _alive(pid)]
    for pid in remaining:
        try:
            os.kill(pid, 9)
        except (OSError, ValueError):
            pass
    deadline = time.time() + 1.0
    while time.time() < deadline and any(_alive(pid) for pid in remaining):
        time.sleep(0.1)
    return [str(pid) for pid in remaining if _alive(pid)]
