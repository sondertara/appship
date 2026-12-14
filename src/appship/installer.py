"""Install / upgrade / rollback / uninstall orchestration for AppImages and repackaged .debs."""

import glob
import inspect
import os
import re
import shutil
import sys
from datetime import datetime
from functools import cmp_to_key

from . import appimage, desktop
from .config import APPLICATIONS_DIR, DEB_DIR, DOWNLOAD_CACHE, HOME, ICONS_DIR, LOCAL_DIR
from .registry import (
    is_within,
    now_str,
    safe_join,
    sanitize_id,
    validate_app_id,
)
from .util import AppShipError, compare_versions, confirm, download, format_size, path_size


def file_kind(path):
    return "appimage" if path.lower().endswith(".appimage") else ""


def _reject_existing_escape(root, path):
    """Refuse to write through a pre-existing symlink that points outside root."""
    if os.path.lexists(path) and not is_within(root, path):
        raise AppShipError(f"路径越界（符号链接）: {path}")


def _first_installed_ts(data):
    """Epoch of the earliest registry date, or None when nothing parses."""
    stamps = [data.get("installed_at", "")]
    stamps += [h.get("date", "") for h in data.get("history", []) if isinstance(h, dict)]
    parsed = []
    for stamp in stamps:
        try:
            parsed.append(datetime.strptime(str(stamp).strip(), "%Y-%m-%d %H:%M:%S").timestamp())
        except (TypeError, ValueError):
            continue
    return min(parsed) if parsed else None


def _accepts_kwarg(fn, name):
    """True when callable ``fn`` can receive keyword argument ``name``."""
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _stop_running_before_replace(app_name, exec_path, folder_path="", *, action="升级", dry_run=False, auto_yes=False):
    """Detect and optionally terminate running processes before replacing an AppImage."""
    prefixes = (folder_path,) if folder_path else ()
    pids = desktop.running_pids(exec_path, exe_prefixes=prefixes)
    if not pids:
        return
    print(f"   ⚠️ 注意: '{app_name}' 正在运行 (PID: {', '.join(pids)})。")
    if dry_run:
        print(f"   [Dry-run] 实际{action}前将提示关闭运行中进程。")
        return
    if not confirm(f"   ❓ 是否先关闭 '{app_name}' 再继续{action}?", default=False, auto_yes=auto_yes):
        raise AppShipError(f"应用正在运行，已取消{action}: {app_name}")
    print(f"   🔄 正在关闭应用进程 (PID: {', '.join(pids)}) ...")
    remaining = desktop.terminate(pids)
    if remaining:
        raise AppShipError(f"进程仍在运行，已取消{action}: {', '.join(remaining)}")


class Installer:
    def __init__(self, registry, plugins):
        self.registry = registry
        self.plugins = plugins

    # ==================================================================
    # Redundant files
    # ==================================================================
    def offer_delete(self, path, reason, dry_run=False, auto_yes=False):
        if not os.path.exists(path):
            return
        size = format_size(path_size(path))
        print(f"   💡 {reason}")
        print(f"      文件位置: {path} (占用空间: {size})")
        if dry_run:
            print("      🔍 [Dry-run] 跳过清理冗余文件。")
            return
        if confirm(f"   🗑️  是否删除该冗余安装包以节省 {size} 磁盘空间?", default=False, auto_yes=auto_yes):
            try:
                os.remove(path)
                print(f"      ✅ 已清理: {os.path.basename(path)}")
            except OSError as e:
                print(f"      ⚠️ 清理失败: {e}")
        else:
            print("      ℹ️  已保留该安装包文件。")

    # ==================================================================
    # Incoming files (batch)
    # ==================================================================
    def analyse(self, path):
        """(kind, app_id, version, meta, plugin) for an incoming file."""
        kind = file_kind(path)
        if kind == "appimage":
            meta = appimage.extract_metadata(path)
            plugin = self.plugins.for_file(path, {"kind": "appimage", "meta": meta})
            app_id = (plugin._call("app_id", meta) if plugin else None) or sanitize_id(meta["app_name"])
            meta["app_id"] = app_id
            return kind, app_id, meta["version"], meta, plugin
        backend = self.plugins.backend_for_file(path, {})
        if backend is None:
            raise AppShipError(f"没有可用的 backend 处理: {os.path.basename(path)}")
        return backend.call("analyze", self, path, required=True)

    def supports_file(self, path):
        if file_kind(path):
            return True
        return self.plugins.backend_for_file(path, {}) is not None

    def process_files(self, targets, dry_run=False, force=False, auto_yes=False):
        if not targets:
            return 0
        failed = 0
        print(f"🚀 发现 {len(targets)} 个待处理的安装包，正在预分析应用信息与版本...")
        groups = {}
        for path in targets:
            try:
                kind, app_id, version, meta, plugin = self.analyse(path)
                app_id = validate_app_id(app_id)
            except Exception as e:
                failed += 1
                print(f"⚠️ 解析 {os.path.basename(path)} 出错: {e}", file=sys.stderr)
                continue
            groups.setdefault(app_id, []).append((version, path, kind, meta, plugin))

        chosen = []
        for app_id, group in groups.items():
            group.sort(key=cmp_to_key(lambda a, b: compare_versions(a[0], b[0])), reverse=True)
            chosen.append((app_id, group[0]))
            if len(group) > 1:
                versions = ", ".join(f"v{g[0]}" for g in group)
                print(f"\n📦 应用 [{app_id}] 有 {len(group)} 个待安装文件 ({versions}):")
                print(f"   🌟 锁定最新版本: v{group[0][0]} ({os.path.basename(group[0][1])})")
                for older in group[1:]:
                    print(f"   ⏭️ 跳过较旧版本: v{older[0]} ({os.path.basename(older[1])})")
                    self.offer_delete(older[1], f"存在更新的安装包 v{group[0][0]}", dry_run, auto_yes)

        todo = []
        for app_id, (version, path, kind, meta, plugin) in chosen:
            current = self.registry.get(app_id)
            cur_ver = current.version if current else ""
            if current and current.installed and not force and cur_ver != "unknown" and version != "unknown":
                cmp_res = compare_versions(version, cur_ver)
                if cmp_res < 0:
                    print(f"\n⚠️  跳过降级: [{current.name}] 待处理 v{version} 低于已安装 v{cur_ver}")
                    self.offer_delete(path, f"待安装包为旧版本 (系统已安装 v{cur_ver})", dry_run, auto_yes)
                    continue
                if cmp_res == 0:
                    print(f"\nℹ️  已是最新: [{current.name}] 已安装同版本 v{cur_ver}")
                    self.offer_delete(path, "系统已存在相同版本，此安装包完全冗余", dry_run, auto_yes)
                    continue
            todo.append((path, kind, meta, plugin))

        if not todo:
            print("\n✨ 所有扫描的应用均已就绪，没有需要安装或升级的应用。")
            return failed
        print(f"\n⚙️  开始安装/升级 ({len(todo)} 款应用)...")
        for path, kind, meta, plugin in todo:
            try:
                if kind == "appimage":
                    self.install_appimage(path, meta, dry_run=dry_run, auto_yes=auto_yes)
                else:
                    backend = self.plugins.backend(kind)
                    if backend is None:
                        raise AppShipError(f"backend 不可用: {kind}")
                    backend.call(
                        "install",
                        self,
                        path,
                        meta=meta,
                        plugin=plugin,
                        dry_run=dry_run,
                        auto_yes=auto_yes,
                        consume=True,
                        required=True,
                    )
            except AppShipError as e:
                failed += 1
                print(f"❌ 安装 {os.path.basename(path)} 失败: {e}", file=sys.stderr)
            except Exception as e:
                failed += 1
                print(f"❌ 安装 {os.path.basename(path)} 时出错: {e!r}", file=sys.stderr)
        if not dry_run:
            desktop.refresh_desktop()
            if failed:
                print(f"\n⚠️ 处理完毕，{failed} 个安装包失败。", file=sys.stderr)
            else:
                print("\n🎉 全部处理完毕！系统应用菜单与图标缓存已刷新。")
        return failed

    # ==================================================================
    # AppImage
    # ==================================================================
    def install_appimage(self, app_path, meta, dry_run=False, auto_yes=False):
        app_id = validate_app_id(meta.get("app_id") or sanitize_id(meta["app_name"]))
        meta["app_id"] = app_id
        folder = app_id
        app_dir = safe_join(LOCAL_DIR, folder)
        target = safe_join(app_dir, f"{folder}.AppImage")
        backup = safe_join(app_dir, f"{folder}.AppImage.old")
        desktop_file = safe_join(APPLICATIONS_DIR, f"{app_id}.desktop")
        _reject_existing_escape(LOCAL_DIR, app_dir)
        _reject_existing_escape(LOCAL_DIR, target)
        _reject_existing_escape(APPLICATIONS_DIR, desktop_file)
        prev = self.registry.get(app_id)
        old_version = prev.version if prev else "未知"
        status = (
            f"🔄 升级 ({old_version} -> {meta['version']})"
            if (prev or os.path.exists(app_dir))
            else f"✨ 首次安装 (版本: {meta['version']})"
        )
        print(f"\n📦 正在处理: {meta['app_name']}  [AppImage]")
        print(f"   文件来源: {os.path.basename(app_path)}")
        print(f"   执行状态: {status}")
        print(f"   主程序路径: {target}")
        in_place = os.path.abspath(app_path) == os.path.abspath(target)
        if not in_place and os.path.exists(target):
            _stop_running_before_replace(
                meta["app_name"],
                target,
                app_dir,
                action="升级",
                dry_run=dry_run,
                auto_yes=auto_yes,
            )
        if dry_run:
            print("   [Dry-run] 跳过实际文件写入。")
            return

        # First install: remember same-named config/cache dirs that already
        # exist. They predate us and are never ours to delete.
        if prev is None:
            preexisting_data = [
                os.path.realpath(item["path"])
                for item in desktop.find_footprints(meta["app_name"], folder, app_id, meta.get("wm_class", ""))
            ]
        else:
            preexisting_data = prev.data.get("preexisting_data")

        os.makedirs(app_dir, exist_ok=True)
        os.makedirs(APPLICATIONS_DIR, exist_ok=True)
        os.makedirs(ICONS_DIR, exist_ok=True)
        staged = target + ".new"
        if not in_place:
            if os.path.lexists(staged):
                os.remove(staged)
            shutil.move(app_path, staged)
            backup_made = False
            try:
                if os.path.exists(target):
                    if os.path.exists(backup):
                        os.remove(backup)
                    os.replace(target, backup)
                    backup_made = True
                    print(f"   🛡️ 已将上一版本保留为备份: {os.path.basename(backup)}")
                os.replace(staged, target)
            except Exception:
                if os.path.lexists(staged):
                    os.remove(staged)
                if backup_made and not os.path.exists(target):
                    os.replace(backup, target)
                raise
        os.chmod(target, 0o755)

        icon = None
        if meta.get("icon_data"):
            icon = safe_join(app_dir, f"icon.{meta['icon_ext']}")
            _reject_existing_escape(app_dir, icon)
            with open(icon, "wb") as f:
                f.write(meta["icon_data"])
            icon_copy = safe_join(ICONS_DIR, f"{app_id}.{meta['icon_ext']}")
            _reject_existing_escape(ICONS_DIR, icon_copy)
            shutil.copy2(icon, icon_copy)
        elif prev and prev.data.get("icon_path"):
            icon = prev.data["icon_path"]

        desktop.write_desktop_entry(meta, target, icon, desktop_file)
        fields = {
            "folder": folder,
            "folder_path": app_dir,
            "exec_path": target,
            "backup_exec_path": backup,
            "desktop_path": desktop_file,
            "icon_path": icon,
            "wm_class": meta.get("wm_class", ""),
        }
        if preexisting_data is not None:
            fields["preexisting_data"] = preexisting_data
        self.registry.register(
            app_id,
            meta["app_name"],
            meta["version"],
            meta["filename"],
            **fields,
        )
        desktop.refresh_desktop()
        print(f"   ✅ 安装就绪! 菜单快捷方式: {desktop_file}")
        desktop.notify("AppShip", f"🎉 {meta['app_name']} 已就绪 (v{meta['version']})", icon=icon or app_id)

    # ==================================================================
    # Upgrade (check + download + install)
    # ==================================================================
    def upgrade(self, checker, query=None, dry_run=False, auto_yes=False):
        failed = 0
        if query:
            app = self.registry.find(query)
            if not app:
                print(f"❌ 未找到应用: {query}\n", file=sys.stderr)
                return 1
            apps = [app]
        else:
            apps = self.registry.apps()
        print(f"\n🔍 正在检查 {len(apps)} 个应用的上游版本...")
        rows = checker.check_many(apps)
        pending = [(a, r) for a, r in rows if r.status == "update" or (r.force and r.download_url)]
        for app, res in rows:
            if res.status == "error":
                print(f"  ⚠️ {app.name}: {res.detail}", file=sys.stderr)
        if not pending:
            print("✨ 所有应用均已是最新版本。\n")
            return 0
        print("\n⬇ 待升级:")
        for app, res in pending:
            print(f"  • {app.name}: {res.local} → {res.remote}  ({res.source})")
        no_url = [(a, r) for a, r in pending if not r.download_url]
        failed += len(no_url)
        for app, _ in no_url:
            print(f"  ⚠️ {app.name}: 上游未提供可直接下载的地址，请手动下载后用 'appship install FILE' 安装")
        pending = [(a, r) for a, r in pending if r.download_url]
        if dry_run or not pending:
            if dry_run:
                print("\n🔍 [Dry-run] 不下载、不安装。")
            return 0 if dry_run else failed
        if not confirm(f"\n❓ 下载并升级以上 {len(pending)} 个应用?", default=False, auto_yes=auto_yes):
            print("❌ 已取消。")
            return 0

        for app, res in pending:
            print(f"\n⬇ 下载 {app.name} {res.remote}")
            print(f"   {res.download_url}")
            try:
                path = download(
                    res.download_url, DOWNLOAD_CACHE, filename=res.filename or None, checksums=res.checksums
                )
            except AppShipError as e:
                failed += 1
                print(f"   ❌ {e}", file=sys.stderr)
                continue
            except Exception as e:
                failed += 1
                print(f"   ❌ 下载时出错: {e!r}", file=sys.stderr)
                continue
            try:
                kind = res.kind or file_kind(path)
                if not kind:
                    backend = self.plugins.backend_for_file(path, {})
                    kind = backend.backend if backend else ""
                if kind == "appimage":
                    meta = appimage.extract_metadata(path)
                    remote_is_version = bool(re.match(r"^\d", res.remote or ""))
                    if remote_is_version and (
                        meta["version"] == "unknown" or compare_versions(res.remote, meta["version"]) > 0
                    ):
                        meta["version"] = res.remote
                    meta["app_name"] = app.name  # keep the registered identity across upgrades
                    meta["app_id"] = app.id
                    meta["filename"] = res.filename or os.path.basename(path)
                    self.install_appimage(path, meta, auto_yes=auto_yes)
                else:
                    backend = self.plugins.backend(kind)
                    if backend is None:
                        raise AppShipError(f"backend 不可用: {kind}")
                    plugin = self.plugins.for_app(app)
                    backend.call(
                        "install",
                        self,
                        path,
                        plugin=plugin,
                        auto_yes=auto_yes,
                        consume=True,
                        required=True,
                    )
            except AppShipError as e:
                failed += 1
                print(f"   ❌ 安装失败: {e}", file=sys.stderr)
            except Exception as e:
                failed += 1
                print(f"   ❌ 安装时出错: {e!r}", file=sys.stderr)
        print()
        return failed

    # ==================================================================
    # Rollback
    # ==================================================================
    def rollback(self, query, auto_yes=False, dry_run=False):
        app = self.registry.find(query)
        if not app:
            print(f"❌ 未找到已注册的应用: '{query}'。请先使用 'appship list' 查看。")
            return False
        if app.kind != "appimage":
            backend = self.plugins.backend(app.kind)
            if backend is None:
                print(f"❌ 没有可用的 backend 处理 {app.kind} 应用。")
                return False
            return bool(backend.call("rollback", self, app, auto_yes=auto_yes, dry_run=dry_run, required=True))
        history = list(app.data.get("history", []))
        prev_version = next(
            (h["version"] for h in reversed(history) if h.get("version") != app.version),
            "previous",
        )
        backup = app.data.get("backup_exec_path")
        curr = app.exec_path
        if not backup or not os.path.exists(backup):
            print(f"❌ '{app.name}' 没有检测到可用的旧版本备份 (.AppImage.old)。")
            return False
        print(f"⏪ 正在为 '{app.name}' 回滚到上一个版本...")
        folder_path = app.data.get("folder_path", "")
        if dry_run:
            _stop_running_before_replace(app.name, curr, folder_path, action="回滚", dry_run=True)
            print(f"   [Dry-run] 将交换 {curr} 与 {backup}")
            return True
        if not confirm(f"❓ 确认回滚 '{app.name}'?", default=False, auto_yes=auto_yes):
            print("❌ 已取消。")
            return False
        try:
            _stop_running_before_replace(app.name, curr, folder_path, action="回滚", dry_run=False, auto_yes=auto_yes)
        except AppShipError as e:
            print(f"❌ {e}", file=sys.stderr)
            return False
        swap = curr + ".swap"
        os.replace(curr, swap)
        os.replace(backup, curr)
        os.replace(swap, backup)  # keep the newer build so the rollback can be undone
        try:
            v = appimage.extract_metadata(curr).get("version")
            if v and v != "unknown":
                prev_version = v
        except Exception:
            pass
        fields = {"source_sig": "", "exec_sig": appimage.exec_signature(curr)}
        history.append({"version": prev_version, "date": now_str(), "file": "(rollback)"})
        self.registry.update(app.id, version=prev_version, history=history, **fields)
        desktop.refresh_desktop()
        print(f"✅ 回滚成功！当前版本: {prev_version}（再执行一次 'appship rollback {app.id}' 可撤销）")
        return True

    # ==================================================================
    # Uninstall
    # ==================================================================
    def uninstall(self, query, dry_run=False, keep_data=False, auto_yes=False, purge_data=False):
        norm = os.path.basename(re.sub(r"\.appimage$", "", query.strip(), flags=re.I).rstrip("/\\"))
        app = self.registry.find(norm)
        folder = ""
        if not app and norm not in (".", ".."):
            try:
                folder = safe_join(LOCAL_DIR, norm)
            except AppShipError:
                folder = ""
            if folder and os.path.isdir(folder):
                from .registry import App

                app_id = sanitize_id(norm)
                app = App(
                    app_id,
                    {
                        "name": norm,
                        "folder": norm,
                        "folder_path": folder,
                        "exec_path": os.path.join(folder, f"{norm}.AppImage"),
                        "desktop_path": os.path.join(APPLICATIONS_DIR, f"{app_id}.desktop"),
                    },
                )
        if not app:
            print(f"❌ 未找到匹配的应用: '{query}'。请先使用 --list 查看。")
            return False
        if app.kind == "appimage":
            return self._uninstall_appimage(app, dry_run, keep_data, auto_yes, purge_data=purge_data)
        backend = self.plugins.backend(app.kind)
        if backend is None:
            print(f"❌ 没有可用的 backend 处理 {app.kind} 应用。")
            return False
        kwargs = {"dry_run": dry_run, "keep_data": keep_data, "auto_yes": auto_yes}
        if _accepts_kwarg(getattr(backend.module, "uninstall", None), "purge_data"):
            kwargs["purge_data"] = purge_data
        return bool(backend.call("uninstall", self, app, required=True, **kwargs))

    def _confirm_and_purge(self, app, sections, pids, dry_run, auto_yes, pre_remove=None, skipped=()):
        protected_roots = (HOME, LOCAL_DIR, DEB_DIR, APPLICATIONS_DIR, ICONS_DIR)

        def protected_root(path):
            real = os.path.realpath(path)
            for root in protected_roots:
                root_real = os.path.realpath(root)
                try:
                    if real == root_real or os.path.commonpath([real, root_real]) == real:
                        return root
                except ValueError:
                    continue
            return ""

        safe_sections = []
        original_count = sum(len(group) for _title, group in sections)
        for title, group in sections:
            safe_group = []
            for item in group:
                root = protected_root(item["path"])
                if root:
                    print(f"   ⚠️ 拒绝删除受保护路径: {item['path']}（属于 {root}）", file=sys.stderr)
                    continue
                safe_group.append(item)
            safe_sections.append((title, safe_group))
        sections = safe_sections
        items = [i for _title, group in sections for i in group]
        if original_count and not items:
            print("   ❌ 所有待清理路径均被安全策略拒绝，已取消。", file=sys.stderr)
            return False
        total = sum(i["size"] for i in items)
        print(f"\n🗑️  卸载与清理确认: [{app.name}]")
        print(f"   预估将清理 {len(items)} 项资源，总计释放空间: {format_size(total)}")
        print("-" * 75)
        for title, group in sections:
            print(f"\n{title}")
            if not group:
                print("   (无)")
            for i in group:
                label = f"[{i['category']}] " if i.get("category") else ""
                print(f"   • {label}[{format_size(i['size'])}] {i['path']}")
        if skipped:
            print("\n🚫 跳过（检测到其他软件的所有权证据，未删除）:")
            for i in skipped:
                print(f"   • [跳过] [{format_size(i['size'])}] {i['path']} — {i.get('reason', '')}")
            print("   💡 确认是你的数据后可加 --purge-data 强制删除。")
        print("\n" + "-" * 75)
        if dry_run:
            print("🔍 [Dry-run] 演练模式结束，未做任何实际删除。")
            return True
        if not confirm("❓ 是否确认彻底清理以上所有项目?", default=False, auto_yes=auto_yes):
            print("❌ 已取消卸载操作。")
            return False
        if pids:
            print(f"   🔄 正在关闭应用进程 (PID: {', '.join(pids)}) ...")
            remaining = desktop.terminate(pids)
            if remaining:
                print(f"   ❌ 进程仍在运行，已取消清理: {', '.join(remaining)}", file=sys.stderr)
                return False
        if pre_remove and not pre_remove():
            return False
        failures = []
        for i in items:
            p = i["path"]
            if not os.path.lexists(p):
                continue
            try:
                shutil.rmtree(p) if i.get("is_dir") and not os.path.islink(p) else os.remove(p)
                print(f"   ✅ 已清除: {p}")
            except OSError as e:
                failures.append((p, e))
                print(f"   ⚠️ 清除失败: {p} ({e})", file=sys.stderr)
        if failures:
            print(f"   ❌ {len(failures)} 项清理失败，保留注册表以便重试。", file=sys.stderr)
            return False
        self.registry.unregister(app.id)
        desktop.refresh_desktop()
        print(f"\n🎉 '{app.name}' 已彻底卸载！共释放 {format_size(total)} 磁盘空间。")
        desktop.notify("AppShip", f"🗑️ {app.name} 已卸载 (释放 {format_size(total)})")
        return True

    def _data_files(self, app, keep_data, *identities):
        """(deletable, skipped) footprint candidates for this app."""
        if keep_data:
            return [], []
        plugin = self.plugins.for_app(app) if self.plugins else None
        extra = (plugin._call("data_dirs", app) if plugin else None) or []
        items = desktop.find_footprints(*identities, extra_dirs=extra)
        data = app.data
        preexisting = data.get("preexisting_data")
        first_installed_ts = None
        if preexisting is None:
            # Legacy entry: no install-time snapshot, fall back to dating.
            first_installed_ts = _first_installed_ts(data)
            preexisting = ()
        return desktop.verify_footprints(
            items,
            preexisting=preexisting,
            first_installed_ts=first_installed_ts,
            exec_path=data.get("exec_path", ""),
            desktop_path=data.get("desktop_path", ""),
        )

    def _uninstall_appimage(self, app, dry_run, keep_data, auto_yes, purge_data=False):
        d = app.data
        folder = d.get("folder", app.name)
        folder_path = d.get("folder_path", os.path.join(LOCAL_DIR, folder))
        if folder_path and not is_within(LOCAL_DIR, folder_path):
            print(f"   ⚠️ 注册表中的应用目录越界，已忽略: {folder_path}", file=sys.stderr)
            folder_path = ""
        desktop_path = d.get("desktop_path", os.path.join(APPLICATIONS_DIR, f"{app.id}.desktop"))
        if desktop_path and not is_within(APPLICATIONS_DIR, desktop_path):
            print(f"   ⚠️ 注册表中的桌面文件越界，已忽略: {desktop_path}", file=sys.stderr)
            desktop_path = ""
        pids = desktop.running_pids(app.exec_path, exe_prefixes=(folder_path,))
        if pids:
            print(f"⚠️ 注意: '{app.name}' 似乎正在运行 (PID: {', '.join(pids)})。")

        def entry(p, desc=""):
            return {"path": p, "size": path_size(p), "is_dir": os.path.isdir(p), "category": desc}

        app_files = []
        if folder_path and os.path.isdir(folder_path):
            app_files.append(entry(folder_path))
        else:
            app_files += [
                entry(p)
                for p in (app.exec_path, d.get("backup_exec_path"))
                if p and os.path.exists(p) and is_within(LOCAL_DIR, p)
            ]
        for lp in desktop.find_loose_installers(app.id, folder, app.name):
            if not (folder_path and os.path.commonpath([folder_path, lp]) == folder_path):
                app_files.append(entry(lp, "散落的执行文件"))

        sys_files, seen = [], set()
        for p in [desktop_path, os.path.join(APPLICATIONS_DIR, f"{app.id}.desktop")]:
            if p and os.path.exists(p) and is_within(APPLICATIONS_DIR, p) and p not in seen:
                seen.add(p)
                sys_files.append(entry(p))
        for pat in (
            f"{glob.escape(app.id)}.*",
            f"hicolor/*/apps/{glob.escape(app.id)}.*",
            f"hicolor/*/apps/{glob.escape(folder)}.*",
        ):
            for ip in glob.glob(os.path.join(ICONS_DIR, pat)):
                if ip not in seen:
                    seen.add(ip)
                    sys_files.append(entry(ip))

        data_files, skipped = self._data_files(app, keep_data, app.name, folder, app.id, d.get("wm_class", ""))
        if purge_data:
            forced = [i for i in skipped if not i.get("reason", "").startswith("由系统包 ")]
            data_files += forced
            skipped = [i for i in skipped if i not in forced]
        sections = [
            ("📦 1. 执行程序与应用目录:", app_files),
            ("🖥️  2. 桌面快捷方式与图标:", sys_files),
            ("🗄️  3. 应用工作数据、配置与缓存:" + (" (已指定 --keep-data，跳过)" if keep_data else ""), data_files),
        ]
        return self._confirm_and_purge(app, sections, pids, dry_run, auto_yes, skipped=skipped)

    # ==================================================================
    # Adopt an already-installed pacman package
    # ==================================================================
    def adopt_pkg(self, pkgname, plugin_name=""):
        for backend in self.plugins.backends():
            if callable(getattr(backend.module, "adopt", None)):
                return backend.call("adopt", self, pkgname, plugin_name, required=True)
        raise AppShipError("没有可用的 backend 支持 adopt")
