import os
from types import SimpleNamespace

import pytest

from appship import installer as installer_mod
from appship.installer import Installer
from appship.util import AppShipError


class FakeRegistry:
    def __init__(self):
        self.data = {}
        self.unregistered = []

    def get(self, app_id):
        return None

    def register(self, app_id, *args, **kwargs):
        self.data[app_id] = kwargs

    def unregister(self, app_id):
        self.unregistered.append(app_id)
        self.data.pop(app_id, None)


def test_install_rejects_traversal_app_id(tmp_path, monkeypatch):
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(tmp_path / "apps"))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    source = tmp_path / "Evil.AppImage"
    source.write_bytes(b"#!/bin/sh\n")
    meta = {
        "app_id": "..",
        "app_name": "Evil",
        "version": "1.0.0",
        "filename": "Evil.AppImage",
        "icon_ext": "png",
        "icon_data": None,
    }
    with pytest.raises(AppShipError, match="无效的应用 ID"):
        Installer(FakeRegistry(), None).install_appimage(str(source), meta)
    assert not (tmp_path / "escape.AppImage").exists()
    assert not (tmp_path / "apps" / ".." / "escape.AppImage").exists()


def test_process_files_counts_analysis_failures(monkeypatch):
    inst = Installer(FakeRegistry(), None)

    def boom(_path):
        raise AppShipError("bad archive")

    monkeypatch.setattr(inst, "analyse", boom)
    assert inst.process_files(["/tmp/broken.AppImage"]) == 1


def test_purge_refuses_protected_root(tmp_path, monkeypatch):
    monkeypatch.setattr(installer_mod, "HOME", str(tmp_path / "home"))
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(tmp_path / "apps"))
    monkeypatch.setattr(installer_mod, "DEB_DIR", str(tmp_path / "debpkgs"))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    registry = FakeRegistry()
    inst = Installer(registry, None)
    app = SimpleNamespace(id="evil", name="Evil")
    sections = [
        (
            "app",
            [{"path": str(tmp_path / "apps"), "size": 1, "is_dir": True, "category": ""}],
        )
    ]
    assert inst._confirm_and_purge(app, sections, [], False, True) is False
    assert registry.unregistered == []


def test_uninstall_ignores_out_of_root_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(tmp_path / "apps"))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    outside = tmp_path / "outside"
    outside.mkdir()
    app = SimpleNamespace(
        id="evil",
        name="Evil",
        kind="appimage",
        exec_path=str(outside / "Evil.AppImage"),
        data={"folder_path": str(outside), "desktop_path": ""},
    )
    inst = Installer(FakeRegistry(), None)
    captured = {}

    def fake_purge(app, sections, pids, dry_run, auto_yes, **kwargs):
        captured["sections"] = sections
        return True

    monkeypatch.setattr(inst, "_confirm_and_purge", fake_purge)
    inst._uninstall_appimage(app, dry_run=True, keep_data=True, auto_yes=True)
    paths = [item["path"] for _title, group in captured["sections"] for item in group]
    assert all(not path.startswith(str(outside)) for path in paths)


def test_install_rejects_symlinked_app_dir(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    outside = tmp_path / "outside"
    apps.mkdir()
    outside.mkdir()
    (apps / "evil").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(apps))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    source = tmp_path / "Evil.AppImage"
    source.write_bytes(b"#!/bin/sh\n")
    meta = {"app_id": "evil", "app_name": "Evil", "version": "1.0.0", "filename": "Evil.AppImage"}
    with pytest.raises(AppShipError, match="符号链接"):
        Installer(FakeRegistry(), None).install_appimage(str(source), meta)
    assert not list(outside.iterdir())


def test_install_stages_replacement_and_keeps_backup(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    applications = tmp_path / "applications"
    icons = tmp_path / "icons"
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(apps))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(applications))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(icons))
    monkeypatch.setattr(installer_mod.desktop, "write_desktop_entry", lambda *a, **k: None)
    monkeypatch.setattr(installer_mod.desktop, "refresh_desktop", lambda: None)
    monkeypatch.setattr(installer_mod.desktop, "notify", lambda *a, **k: None)

    registry = FakeRegistry()
    inst = Installer(registry, None)
    first = tmp_path / "Demo-1.0.AppImage"
    first.write_bytes(b"v1")
    meta = {"app_id": "demo", "app_name": "Demo", "version": "1.0", "filename": "Demo-1.0.AppImage"}
    inst.install_appimage(str(first), meta)
    target = apps / "demo" / "demo.AppImage"
    assert target.read_bytes() == b"v1"

    second = tmp_path / "Demo-2.0.AppImage"
    second.write_bytes(b"v2")
    inst.install_appimage(str(second), {**meta, "version": "2.0", "filename": "Demo-2.0.AppImage"})
    assert target.read_bytes() == b"v2"
    assert (apps / "demo" / "demo.AppImage.old").read_bytes() == b"v1"


def test_first_install_records_preexisting_data(tmp_path, monkeypatch):
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(tmp_path / "apps"))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    preexisting = tmp_path / "home" / ".config" / "demo"
    preexisting.mkdir(parents=True)
    monkeypatch.setattr(
        installer_mod.desktop,
        "find_footprints",
        lambda *a, **k: [{"category": "配置目录", "path": str(preexisting), "size": 1, "is_dir": True}],
    )
    monkeypatch.setattr(installer_mod.desktop, "refresh_desktop", lambda: None)
    monkeypatch.setattr(installer_mod.desktop, "notify", lambda *a, **k: None)
    source = tmp_path / "Demo.AppImage"
    source.write_bytes(b"#!/bin/sh\necho hi\n")
    meta = {
        "app_id": "demo",
        "app_name": "Demo",
        "version": "1.0.0",
        "filename": "Demo.AppImage",
        "icon_ext": "png",
        "icon_data": None,
        "wm_class": "Demo",
    }
    registry = FakeRegistry()
    Installer(registry, None).install_appimage(str(source), meta)
    assert registry.data["demo"]["preexisting_data"] == [str(preexisting.resolve())]


def test_data_files_skips_preexisting_candidate(tmp_path, monkeypatch):
    candidate = tmp_path / "home" / ".config" / "demo"
    candidate.mkdir(parents=True)
    monkeypatch.setattr(
        installer_mod.desktop,
        "find_footprints",
        lambda *a, **k: [{"category": "配置目录", "path": str(candidate), "size": 1, "is_dir": True}],
    )
    monkeypatch.setattr(installer_mod.desktop, "_desktop_claims", lambda: {})
    monkeypatch.setattr(installer_mod.desktop, "package_owner", lambda _p: "")
    app = SimpleNamespace(
        id="demo",
        name="Demo",
        data={
            "preexisting_data": [str(candidate.resolve())],
            "exec_path": str(tmp_path / "apps" / "demo" / "demo.AppImage"),
            "desktop_path": "",
        },
    )
    kept, skipped = Installer(SimpleNamespace(find=lambda _q: app), None)._data_files(app, False, "demo")
    assert kept == []
    assert "安装前已存在" in skipped[0]["reason"]


def test_data_files_legacy_entry_uses_first_install_date(tmp_path, monkeypatch):
    candidate = tmp_path / "home" / ".config" / "demo"
    candidate.mkdir(parents=True)
    old = 1_000_000
    os.utime(candidate, (old, old))
    monkeypatch.setattr(
        installer_mod.desktop,
        "find_footprints",
        lambda *a, **k: [{"category": "配置目录", "path": str(candidate), "size": 1, "is_dir": True}],
    )
    monkeypatch.setattr(installer_mod.desktop, "_desktop_claims", lambda: {})
    monkeypatch.setattr(installer_mod.desktop, "package_owner", lambda _p: "")
    app = SimpleNamespace(
        id="demo",
        name="Demo",
        data={
            "installed_at": "2026-01-01 00:00:00",
            "history": [{"version": "1.0.0", "date": "2025-12-01 00:00:00"}],
            "exec_path": str(tmp_path / "apps" / "demo" / "demo.AppImage"),
        },
    )
    kept, skipped = Installer(SimpleNamespace(find=lambda _q: app), None)._data_files(app, False, "demo")
    assert kept == []
    assert "早于本应用首次安装记录" in skipped[0]["reason"]


def test_accepts_kwarg_filters_legacy_plugin_hooks():
    def legacy(installer, app, dry_run=False, keep_data=False, auto_yes=False): ...

    def current(installer, app, dry_run=False, keep_data=False, auto_yes=False, purge_data=False): ...

    assert installer_mod._accepts_kwarg(legacy, "purge_data") is False
    assert installer_mod._accepts_kwarg(current, "purge_data") is True


def test_upgrade_aborts_when_running_and_not_confirmed(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(apps))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    target = apps / "demo" / "demo.AppImage"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"v1")
    incoming = tmp_path / "Demo-2.0.AppImage"
    incoming.write_bytes(b"v2")

    monkeypatch.setattr(installer_mod.desktop, "running_pids", lambda *a, **k: ["4242"])
    monkeypatch.setattr(installer_mod, "confirm", lambda *a, **k: False)
    terminated = []
    monkeypatch.setattr(installer_mod.desktop, "terminate", lambda pids: terminated.extend(pids) or [])

    meta = {"app_id": "demo", "app_name": "Demo", "version": "2.0", "filename": "Demo-2.0.AppImage"}
    with pytest.raises(AppShipError, match="正在运行"):
        Installer(FakeRegistry(), None).install_appimage(str(incoming), meta)

    assert terminated == []
    assert target.read_bytes() == b"v1"
    assert incoming.read_bytes() == b"v2"


def test_upgrade_terminates_running_process_when_confirmed(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(apps))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    monkeypatch.setattr(installer_mod.desktop, "write_desktop_entry", lambda *a, **k: None)
    monkeypatch.setattr(installer_mod.desktop, "refresh_desktop", lambda: None)
    monkeypatch.setattr(installer_mod.desktop, "notify", lambda *a, **k: None)
    target = apps / "demo" / "demo.AppImage"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"v1")
    incoming = tmp_path / "Demo-2.0.AppImage"
    incoming.write_bytes(b"v2")

    monkeypatch.setattr(installer_mod.desktop, "running_pids", lambda *a, **k: ["4242"])
    terminated = []
    monkeypatch.setattr(installer_mod.desktop, "terminate", lambda pids: terminated.extend(pids) or [])

    meta = {"app_id": "demo", "app_name": "Demo", "version": "2.0", "filename": "Demo-2.0.AppImage"}
    Installer(FakeRegistry(), None).install_appimage(str(incoming), meta, auto_yes=True)

    assert terminated == ["4242"]
    assert target.read_bytes() == b"v2"
    assert (apps / "demo" / "demo.AppImage.old").read_bytes() == b"v1"


def test_upgrade_aborts_when_process_refuses_to_terminate(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    monkeypatch.setattr(installer_mod, "LOCAL_DIR", str(apps))
    monkeypatch.setattr(installer_mod, "APPLICATIONS_DIR", str(tmp_path / "applications"))
    monkeypatch.setattr(installer_mod, "ICONS_DIR", str(tmp_path / "icons"))
    target = apps / "demo" / "demo.AppImage"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"v1")
    incoming = tmp_path / "Demo-2.0.AppImage"
    incoming.write_bytes(b"v2")

    monkeypatch.setattr(installer_mod.desktop, "running_pids", lambda *a, **k: ["4242"])
    monkeypatch.setattr(installer_mod.desktop, "terminate", lambda pids: list(pids))

    meta = {"app_id": "demo", "app_name": "Demo", "version": "2.0", "filename": "Demo-2.0.AppImage"}
    with pytest.raises(AppShipError, match="仍在运行"):
        Installer(FakeRegistry(), None).install_appimage(str(incoming), meta, auto_yes=True)

    assert target.read_bytes() == b"v1"
    assert incoming.read_bytes() == b"v2"


def test_rollback_aborts_when_running_and_not_confirmed(tmp_path, monkeypatch):
    app_dir = tmp_path / "apps" / "demo"
    app_dir.mkdir(parents=True)
    curr = app_dir / "demo.AppImage"
    backup = app_dir / "demo.AppImage.old"
    curr.write_bytes(b"v2")
    backup.write_bytes(b"v1")
    app = SimpleNamespace(
        id="demo",
        name="Demo",
        kind="appimage",
        version="2.0",
        exec_path=str(curr),
        data={"folder_path": str(app_dir), "backup_exec_path": str(backup), "history": []},
    )
    registry = SimpleNamespace(find=lambda _q: app, update=lambda *a, **k: None)
    monkeypatch.setattr(installer_mod.desktop, "running_pids", lambda *a, **k: ["4242"])
    answers = iter([True, False])  # confirm rollback, decline closing running app
    monkeypatch.setattr(installer_mod, "confirm", lambda *a, **k: next(answers))

    assert Installer(registry, None).rollback("demo") is False
    assert curr.read_bytes() == b"v2"
    assert backup.read_bytes() == b"v1"
