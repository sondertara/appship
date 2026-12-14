import pytest

from appship.registry import (
    AppRegistry,
    RegistryLock,
    is_within,
    safe_join,
    sanitize_folder_name,
    sanitize_id,
    validate_app_id,
)
from appship.util import AppShipError


def test_registry_round_trip(tmp_path):
    db = tmp_path / "apps.json"
    app_dir = tmp_path / "Foo"
    app_dir.mkdir()
    exec_path = app_dir / "Foo.AppImage"
    exec_path.write_bytes(b"fake")
    backup = app_dir / "Foo.AppImage.old"
    desktop = tmp_path / "foo.desktop"
    registry = AppRegistry(db_path=str(db))
    registry.register(
        "foo",
        "Foo",
        "1.0.0",
        "Foo.AppImage",
        folder="Foo",
        folder_path=str(app_dir),
        exec_path=str(exec_path),
        backup_exec_path=str(backup),
        desktop_path=str(desktop),
        icon_path="",
        wm_class="Foo",
    )
    app = registry.get("foo")
    assert app is not None
    assert app.name == "Foo"
    assert app.version == "1.0.0"
    assert app.installed is True
    assert registry.find("Foo").id == "foo"

    reloaded = AppRegistry(db_path=str(db))
    assert reloaded.get("foo").version == "1.0.0"


def test_sanitize_id_strips_channel_words():
    assert sanitize_id("Foo (Beta)") == "foo"
    assert sanitize_id("Bar - Insiders") == "bar"
    assert sanitize_folder_name("OpenChamber") == "openchamber"


def test_sanitize_id_never_keeps_dot_traversal():
    assert sanitize_id("..") == "app"
    assert sanitize_id(".") == "app"
    assert sanitize_id(".hidden") == "hidden"


@pytest.mark.parametrize("bad", ["", " ", ".", "..", "../x", "a/b", "-x", "A"])
def test_validate_app_id_rejects_path_and_option_like_values(bad):
    with pytest.raises(AppShipError):
        validate_app_id(bad)


def test_validate_app_id_accepts_normal_ids():
    assert validate_app_id("antigravity-insiders") == "antigravity-insiders"


def test_safe_join_rejects_parent(tmp_path):
    with pytest.raises(AppShipError, match="路径越界"):
        safe_join(tmp_path, "..")
    assert is_within(tmp_path, tmp_path / "child") is True


def test_malformed_registry_root_is_quarantined(tmp_path):
    db = tmp_path / "apps.json"
    db.write_text("[]\n", encoding="utf-8")
    registry = AppRegistry(db_path=str(db))
    assert registry.db == {}
    assert list(tmp_path.glob("apps.json.corrupt.*"))


def test_save_is_reentrant_while_process_lock_is_held(tmp_path):
    db = tmp_path / "apps.json"
    registry = AppRegistry(db_path=str(db))
    with RegistryLock(db):
        registry.register("foo", "Foo", "1.0.0", "Foo.AppImage")
    assert AppRegistry(db_path=str(db)).get("foo").version == "1.0.0"
