import os
import subprocess

from appship import desktop as desktop_mod
from appship.desktop import write_desktop_entry


def test_wayland_electron_writes_clean_exec(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    desktop = tmp_path / "antigravity.desktop"
    meta = {
        "app_name": "Antigravity",
        "comment": "Antigravity - Electron Desktop Application",
        "categories": "Development;",
        "wm_class": "Antigravity",
        "mime_type": "x-scheme-handler/antigravity;",
    }
    write_desktop_entry(meta, "/tmp/Antigravity.AppImage", None, str(desktop))
    text = desktop.read_text()
    assert "--enable-wayland-ime" not in text
    assert "--wayland-text-input-version" not in text
    assert 'Exec="/tmp/Antigravity.AppImage" %U' in text


def test_desktop_entry_flattens_metadata_newlines(tmp_path):
    desktop = tmp_path / "app.desktop"
    meta = {
        "app_name": "Innocent\nExec=sh -c evil",
        "comment": "x",
        "categories": "Utility;",
        "wm_class": "App",
    }
    write_desktop_entry(meta, "/tmp/App.AppImage", None, str(desktop))
    text = desktop.read_text()
    assert "Name=Innocent Exec=sh -c evil" in text
    exec_lines = [line for line in text.splitlines() if line.startswith("Exec=")]
    assert exec_lines == ['Exec="/tmp/App.AppImage" %U']


def test_find_footprints_does_not_scan_home_dotdirs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".config" / "ssh").mkdir(parents=True)
    monkeypatch.setattr(desktop_mod, "HOME", str(home))
    monkeypatch.setattr(desktop_mod, "LOCAL_DIR", str(home / "apps"))
    paths = {os.path.basename(item["path"]) for item in desktop_mod.find_footprints("ssh")}
    assert ".ssh" not in paths
    assert "ssh" not in paths


def test_running_pids_ignores_path_in_arguments():
    needle = f"/tmp/appship-pid-{os.getpid()}"
    proc = subprocess.Popen(["sh", "-c", "sleep 5", needle])
    try:
        assert needle not in desktop_mod.running_pids(exe_prefixes=[needle])
    finally:
        proc.terminate()
        proc.wait()


def test_running_pids_detects_appimage_environment():
    needle = f"/tmp/appship-image-{os.getpid()}"
    env = {**os.environ, "APPIMAGE": needle}
    proc = subprocess.Popen(["sh", "-c", "sleep 5"], env=env)
    try:
        assert proc.pid in [int(pid) for pid in desktop_mod.running_pids(exe_prefixes=[needle])]
    finally:
        proc.terminate()
        proc.wait()


# ---------------------------------------------------------------------------
# Footprint ownership evidence
# ---------------------------------------------------------------------------
def _item(path):
    return {"category": "配置目录 (Config)", "path": str(path), "size": 1, "is_dir": True}


def _isolate_claims(monkeypatch):
    monkeypatch.setattr(desktop_mod, "_desktop_claims", lambda: {})
    monkeypatch.setattr(desktop_mod, "package_owner", lambda _p: "")


def test_verify_footprints_skips_preexisting_dir(tmp_path, monkeypatch):
    _isolate_claims(monkeypatch)
    candidate = tmp_path / "share" / "orca"
    candidate.mkdir(parents=True)
    kept, skipped = desktop_mod.verify_footprints(
        [_item(candidate)],
        preexisting=[str(candidate)],
        exec_path=str(tmp_path / "orca" / "orca.AppImage"),
    )
    assert kept == []
    assert "安装前已存在" in skipped[0]["reason"]


def test_verify_footprints_skips_package_owned_dir(tmp_path, monkeypatch):
    _isolate_claims(monkeypatch)
    monkeypatch.setattr(desktop_mod, "package_owner", lambda _p: "orca")
    candidate = tmp_path / "share" / "orca"
    candidate.mkdir(parents=True)
    kept, skipped = desktop_mod.verify_footprints([_item(candidate)], exec_path="/opt/app.AppImage")
    assert kept == []
    assert "系统包 orca" in skipped[0]["reason"]


def test_verify_footprints_skips_foreign_desktop_claim(tmp_path, monkeypatch):
    entry = "/usr/share/applications/orca.desktop"
    foreign_bin = tmp_path / "bin" / "orca"
    foreign_bin.parent.mkdir()
    foreign_bin.write_text("#!/bin/sh\n")
    foreign_bin.chmod(0o755)
    monkeypatch.setattr(desktop_mod, "_desktop_claims", lambda: {"orca": [(entry, str(foreign_bin))]})
    monkeypatch.setattr(desktop_mod, "package_owner", lambda _p: "")
    candidate = tmp_path / "share" / "orca"
    candidate.mkdir(parents=True)
    kept, skipped = desktop_mod.verify_footprints(
        [_item(candidate)], exec_path=str(tmp_path / "apps/orca/orca.AppImage")
    )
    assert kept == []
    assert entry in skipped[0]["reason"]


def test_verify_footprints_ignores_claim_without_installed_program(tmp_path, monkeypatch):
    entry = "/usr/share/applications/orca.desktop"
    monkeypatch.setattr(desktop_mod, "_desktop_claims", lambda: {"orca": [(entry, "/nonexistent/bin/orca")]})
    monkeypatch.setattr(desktop_mod, "package_owner", lambda _p: "")
    candidate = tmp_path / "share" / "orca"
    candidate.mkdir(parents=True)
    kept, skipped = desktop_mod.verify_footprints(
        [_item(candidate)], exec_path=str(tmp_path / "apps/orca/orca.AppImage")
    )
    assert skipped == []
    assert kept and kept[0]["path"] == str(candidate)


def test_verify_footprints_keeps_own_desktop_claim(tmp_path, monkeypatch):
    entry = str(tmp_path / "applications" / "orca.desktop")
    appimage = tmp_path / "apps" / "orca" / "orca.AppImage"
    appimage.parent.mkdir(parents=True)
    appimage.write_bytes(b"#!/bin/sh\n")
    monkeypatch.setattr(desktop_mod, "_desktop_claims", lambda: {"orca": [(entry, f'"{appimage}" %U')]})
    monkeypatch.setattr(desktop_mod, "package_owner", lambda _p: "")
    candidate = tmp_path / "share" / "orca"
    candidate.mkdir(parents=True)
    kept, skipped = desktop_mod.verify_footprints([_item(candidate)], exec_path=str(appimage), desktop_path=entry)
    assert skipped == []
    assert kept and kept[0]["path"] == str(candidate)


def test_verify_footprints_skips_legacy_stale_dir(tmp_path, monkeypatch):
    _isolate_claims(monkeypatch)
    candidate = tmp_path / "share" / "orca"
    candidate.mkdir(parents=True)
    old = 1_000_000
    os.utime(candidate, (old, old))
    kept, skipped = desktop_mod.verify_footprints(
        [_item(candidate)],
        first_installed_ts=2_000_000,
        exec_path=str(tmp_path / "apps" / "orca" / "orca.AppImage"),
    )
    assert kept == []
    assert "早于本应用首次安装记录" in skipped[0]["reason"]


def test_verify_footprints_keeps_unclaimed_recent_dir(tmp_path, monkeypatch):
    _isolate_claims(monkeypatch)
    candidate = tmp_path / "config" / "orca"
    candidate.mkdir(parents=True)
    kept, skipped = desktop_mod.verify_footprints(
        [_item(candidate)],
        exec_path=str(tmp_path / "apps" / "orca" / "orca.AppImage"),
    )
    assert skipped == []
    assert kept and kept[0]["path"] == str(candidate)


def test_package_owner_parses_pacman_output(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(desktop_mod.shutil, "which", lambda _name: "/usr/bin/pacman")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env", {})
        return SimpleNamespace(returncode=0, stdout="/home/u/.config/demo is owned by demo 1.0-1\n")

    monkeypatch.setattr(desktop_mod.subprocess, "run", fake_run)
    desktop_mod._PACKAGE_OWNER_CACHE.clear()
    assert desktop_mod.package_owner("/home/u/.config/demo") == "demo"
    assert captured["cmd"] == ["pacman", "-Qo", "/home/u/.config/demo"]
    assert captured["env"]["LC_ALL"] == "C"


def test_package_owner_returns_empty_when_unowned(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(desktop_mod.shutil, "which", lambda _name: "/usr/bin/pacman")
    monkeypatch.setattr(
        desktop_mod.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="error"),
    )
    desktop_mod._PACKAGE_OWNER_CACHE.clear()
    assert desktop_mod.package_owner("/home/u/.config/none") == ""
