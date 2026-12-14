# Changelog

## Unreleased

- Add the `zcode` built-in plugin: the bundled `app-update.yml` points at a
  development `localhost` URL, so checks now poll ZCode's official Electron
  manifest (`/api/v1/releases/electron/manifest`) and pick the linux AppImage
  with its sha512.
- Uninstall now verifies ownership before deleting config/cache/data candidates:
  a first install snapshots same-named dirs that already existed and never
  deletes them; candidates owned by a pacman package or claimed by an installed
  foreign desktop entry are skipped; legacy registry entries fall back to
  comparing data mtimes with the first install date. Skipped paths are listed
  with reasons, and `--purge-data` overrides the guard (package-owned paths stay
  protected).
- Stop auto-injecting `--enable-wayland-ime --wayland-text-input-version=3` into
  generated `.desktop` entries so strict CLI/wrapper apps (e.g. Paseo) launch
  reliably; all entries now write clean `Exec="<path>" %U`.
- Check for running AppImage processes before upgrading or rolling back, and
  prompt to terminate them before replacing binaries on disk.
- Support GitHub Release `SHA256SUMS*` / `<asset>.sha256` fallback checksums and
  HTTP `Range` resumable downloads with retries.

## 0.2.2

- Validate app IDs and contain AppImage install/uninstall paths; reject `.`/`..`,
  path traversal, and pre-existing symlinked targets.
- Uninstall no longer scans home dot-directories, protects credential dirs,
  refuses protected roots, aborts if processes survive, and keeps the registry
  when any cleanup fails.
- Process detection matches executable/argv0/`APPIMAGE` instead of arbitrary
  command-line substrings; termination waits, then escalates to SIGKILL.
- `main` reports unexpected exceptions without a traceback (unless verbose) and
  install/scan/upgrade/uninstall/rollback return non-zero on failure.
- `download` converts body-read transport errors and uses unique `.part` files.
- Registry saves use a lock, unique temp file, and fsync; the CLI holds the
  registry lock for the whole command, so concurrent runs cannot lose entries.
  Malformed roots are quarantined.
- AppImage replacement is staged and atomically swapped; a failed swap restores
  the previous backup.
- Plugin `match`/`match_file` failures are reported instead of silently falling
  through; backends missing required hooks are rejected at load.
- 7z member names are validated before extraction; icon reads are capped.
- Desktop entries flatten metadata values and preserve Wayland IME flags for
  headless installs.
- Deb backend validates plugin-supplied package names; backends missing
  `analyze`/`install` are rejected at load.

## 0.2.1

- `check` no longer aborts the whole run when one app's upstream request hits
  an unexpected transport error; it is reported as that app's `检查失败` row.
- `http_request` now converts connection resets and truncated responses during
  body reads (`OSError`, `http.client.HTTPException`) into `AppShipError`.

## 0.2.0

- Plugin API v1: backend plugins, availability/system detection, API version
  handshake, `REQUIRES_BACKEND`, structured plugin status, and `--no-plugins`.
- deb → pacman is now an optional built-in backend plugin (`deb`), enabled only
  when `pacman`, `makepkg`, `bsdtar`, `fakeroot`, and `sudo` are present.
- Core `installer`/`registry`/`doctor` no longer import pacman-specific logic.
- `codebuddy` declares `REQUIRES_BACKEND = 'deb'` and preserves
  `chrome-sandbox` setuid on repacks.
- `scan` only includes `.deb` when the deb backend is available.

## 0.1.0

- First public release.
- Subcommand CLI: `install`, `scan`, `list`, `check`, `upgrade`, `uninstall`,
  `rollback`, `history`, `repair`, `migrate`, `set-source`, `adopt`, `plugins`,
  `doctor`, `version`, and `help`.
- Packaged as `appship` with the `appship` console script.
- XDG paths for installed apps, registry, plugins, deb builds, and cache.
- Legacy `~/local` detection plus `appship migrate --dry-run/--apply`.
- Built-in plugins (`antigravity`, `codebuddy`, `wechat`) with user overrides
  from the XDG plugin directory.
- `install.sh` standalone zipapp installer with SHA256 verification,
  mirror/offline support, and `--uninstall`.
- `doctor`, JSON output, and `check --exit-code`.
- Safer process matching for uninstall/rollback.
