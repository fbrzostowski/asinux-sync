"""Greyed-out dock icons for pinned apps that aren't installed here.

The dock (favorite-apps) syncs by desktop-file id, so an app pinned on another
computer simply vanishes from the dock here when it isn't installed. For every
such app that Flathub has, refresh() writes a placeholder desktop file with the
same id into ~/.local/share/applications: a greyed copy of the app's icon with
a download badge, launching `asinux_sync.cli install-app <id>`. install_app()
opens the Asinux installer (asinux-install) for it and removes the placeholder
once it's installed (the real desktop file, exported by Flatpak, takes its place).

Placeholders are marked with PLACEHOLDER_KEY; nothing else is ever touched.
They disappear again when the feature is switched off, the app is unpinned,
or the app gets installed some other way.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
from gi.repository import GLib  # noqa: E402

from . import config as config_module
from .modules import gsettings_util

logger = logging.getLogger(__name__)

PLACEHOLDER_KEY = "X-Asinux-Sync-Placeholder"
REMOTE = "flathub"
CODE_ROOT = Path(__file__).resolve().parent.parent
# How long a "not on Flathub" answer is trusted before asking again.
NEGATIVE_TTL_SECONDS = 24 * 3600


def _user_apps_dir() -> Path:
    return Path(GLib.get_user_data_dir()) / "applications"


def _icons_dir() -> Path:
    return config_module.STATE_DIR / "placeholder-icons"


def _cache_path() -> Path:
    return config_module.STATE_DIR / "placeholder-apps.json"


def _app_dirs() -> list[Path]:
    """Every folder desktop files are looked up in, user one first."""
    dirs = [_user_apps_dir()]
    dirs += [Path(d) / "applications" for d in GLib.get_system_data_dirs()]
    # Flatpak's exports are in XDG_DATA_DIRS of a login session, but not
    # necessarily in a systemd user service's environment.
    dirs += [Path(GLib.get_user_data_dir()) / "flatpak/exports/share/applications",
             Path("/var/lib/flatpak/exports/share/applications")]
    return list(dict.fromkeys(dirs))


def is_placeholder(path: Path) -> bool:
    try:
        return f"{PLACEHOLDER_KEY}=true" in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def is_installed(desktop_id: str) -> bool:
    """Is there a real (non-placeholder) desktop file for this id?"""
    for directory in _app_dirs():
        path = directory / desktop_id
        if path.is_file() and not is_placeholder(path):
            return True
    return False


def favorites() -> list[str]:
    try:
        return gsettings_util.get_strv("org.gnome.shell", "favorite-apps")
    except Exception:  # no GNOME Shell schema here
        return []


# -- Flathub lookups -----------------------------------------------------------

def _load_cache() -> dict:
    try:
        return json.loads(_cache_path().read_text())
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict) -> None:
    _cache_path().parent.mkdir(parents=True, exist_ok=True)
    _cache_path().write_text(json.dumps(cache, indent=2))


def flathub_name(app_id: str) -> str | None:
    """The app's name if Flathub has it, else None."""
    try:
        r = subprocess.run(["flatpak", "remote-info", REMOTE, app_id],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        if line.strip():
            return line.strip().split(" - ", 1)[0]
    return app_id


def _lookup(app_id: str, cache: dict) -> str | None:
    entry = cache.get(app_id)
    if entry and (entry.get("name") or time.time() - entry.get("checked", 0) < NEGATIVE_TTL_SECONDS):
        return entry.get("name")
    name = flathub_name(app_id)
    cache[app_id] = {"name": name, "checked": time.time()}
    return name


# -- icons ---------------------------------------------------------------------

def _icon_roots() -> list[Path]:
    roots = [Path(GLib.get_user_data_dir()) / "icons", Path.home() / ".icons"]
    roots += [Path(d) / "icons" for d in GLib.get_system_data_dirs()]
    return list(dict.fromkeys(roots))


def _find_theme(name: str) -> Path | None:
    for root in _icon_roots():
        if (root / name / "index.theme").is_file():
            return root / name
    return None


def _theme_chain(name: str) -> list[Path]:
    """The theme's folder and those it inherits from, hicolor last."""
    chain: list[Path] = []
    queue = [name]
    while queue:
        folder = _find_theme(queue.pop(0))
        if folder is None or folder in chain:
            continue
        chain.append(folder)
        for line in (folder / "index.theme").read_text(errors="replace").splitlines():
            if line.startswith("Inherits="):
                queue += [t.strip() for t in line.split("=", 1)[1].split(",") if t.strip()]
                break
    hicolor = _find_theme("hicolor")
    if hicolor and hicolor not in chain:
        chain.append(hicolor)
    return chain


def _size_rank(directory: str) -> tuple:
    # Prefer scalable, then the biggest bitmaps.
    head = directory.split("/")[0]
    if head.startswith("scalable"):
        return (0, 0)
    digits = "".join(c for c in head.split("x")[0] if c.isdigit())
    return (1, -int(digits or 0))


def theme_icon(app_id: str, theme: str) -> Path | None:
    """The app's icon in the given icon theme (or what it inherits from)."""
    for folder in _theme_chain(theme):
        directories = []
        for line in (folder / "index.theme").read_text(errors="replace").splitlines():
            if line.startswith("Directories="):
                directories = [d.strip() for d in line.split("=", 1)[1].split(",") if "apps" in d]
                break
        for directory in sorted(directories, key=_size_rank):
            for ext in (".svg", ".png"):
                path = folder / directory / f"{app_id}{ext}"
                if path.is_file():
                    return path
    return None


def current_icon_theme() -> str:
    try:
        return gsettings_util.get_string("org.gnome.desktop.interface", "icon-theme")
    except Exception:
        return "Adwaita"


def _appstream_icon(app_id: str) -> Path | None:
    for base in (Path("/var/lib/flatpak/appstream"), Path(GLib.get_user_data_dir()) / "flatpak/appstream"):
        for size in ("128x128", "64x64"):
            for path in base.glob(f"{REMOTE}/*/active/icons/{size}/{app_id}.png"):
                return path
    return None


_BADGE = """
  <circle cx="98" cy="98" r="26" fill="#3584e4" stroke="#ffffff" stroke-width="5"/>
  <path d="M98 84 v22 M88 97 l10 10 l10 -10 M86 113 h24" fill="none" stroke="#ffffff"
        stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>"""


def icon_svg(image: bytes | None, mime: str = "image/png") -> str:
    """A greyed, faded app icon (or a plain tile) with a download badge."""
    if image:
        uri = f"data:{mime};base64,{base64.b64encode(image).decode()}"
        art = (f'<image href="{uri}" xlink:href="{uri}" '
               f'x="0" y="0" width="128" height="128" filter="url(#grey)" opacity="0.55"/>')
    else:
        art = '<rect x="12" y="12" width="104" height="104" rx="24" fill="#9a9996" opacity="0.55"/>'
    return f"""<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
     width="128" height="128" viewBox="0 0 128 128">
  <defs><filter id="grey"><feColorMatrix type="saturate" values="0"/></filter></defs>
  {art}{_BADGE}
</svg>
"""


# -- placeholders --------------------------------------------------------------

def _desktop_entry(desktop_id: str, name: str, icon: Path) -> str:
    app_id = desktop_id.removesuffix(".desktop")
    exec_line = f"env PYTHONPATH={CODE_ROOT} {sys.executable} -m asinux_sync.cli install-app {app_id}"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={name}\n"
        "Comment=Not installed on this computer - click to install it from Flathub\n"
        f"Icon={icon}\n"
        f"Exec={exec_line}\n"
        "Terminal=false\n"
        "StartupNotify=false\n"
        f"{PLACEHOLDER_KEY}=true\n"
    )


def _placeholders() -> list[Path]:
    directory = _user_apps_dir()
    if not directory.is_dir():
        return []
    return [p for p in directory.glob("*.desktop") if is_placeholder(p)]


def _write_icon(app_id: str, theme: str) -> Path:
    """The placeholder icon, from the user's icon theme when it has the app,
    else Flathub's. Its file name carries a hash of the content, so a new
    icon theme gives a new path and the Shell can't keep showing the old one."""
    source = theme_icon(app_id, theme) or _appstream_icon(app_id)
    mime = "image/svg+xml" if source and source.suffix == ".svg" else "image/png"
    svg = icon_svg(source.read_bytes() if source else None, mime)
    digest = hashlib.sha256(svg.encode()).hexdigest()[:12]
    icon = _icons_dir() / f"{app_id}-{digest}.svg"
    if not icon.exists():
        icon.parent.mkdir(parents=True, exist_ok=True)
        icon.write_text(svg)
    for old in _icon_files(app_id):
        if old != icon:
            old.unlink(missing_ok=True)
    return icon


def _icon_files(app_id: str) -> list[Path]:
    """This app's placeholder icons: <id>-<12 hex>.svg (and <id>.svg from before)."""
    found = []
    for path in _icons_dir().glob(f"{app_id}*.svg"):
        rest = path.name[len(app_id):-len(".svg")]
        if rest == "" or (len(rest) == 13 and rest[0] == "-"
                          and all(c in "0123456789abcdef" for c in rest[1:])):
            found.append(path)
    return found


def remove(desktop_id: str) -> None:
    path = _user_apps_dir() / desktop_id
    if is_placeholder(path):
        path.unlink(missing_ok=True)
    for icon in _icon_files(desktop_id.removesuffix(".desktop")):
        icon.unlink(missing_ok=True)


def refresh(enabled: bool) -> list[str]:
    """Bring the placeholders in line with the dock. Returns the ids that
    have one now."""
    pinned = favorites() if enabled else []
    # Drop the ones no longer wanted first.
    for path in _placeholders():
        if path.name not in pinned or is_installed(path.name):
            logger.info("removing placeholder %s", path.name)
            remove(path.name)
    if not enabled:
        return []

    cache = _load_cache()
    theme = current_icon_theme()
    shown = []
    for desktop_id in pinned:
        if not desktop_id.endswith(".desktop") or is_installed(desktop_id):
            continue
        target = _user_apps_dir() / desktop_id
        if target.exists() and not is_placeholder(target):
            continue  # someone's own file: not ours to replace
        app_id = desktop_id.removesuffix(".desktop")
        name = _lookup(app_id, cache)
        if name is None:
            continue  # not on Flathub: nothing we could install
        icon = _write_icon(app_id, theme)
        entry = _desktop_entry(desktop_id, name, icon)
        if not target.exists() or target.read_text(encoding="utf-8", errors="replace") != entry:
            logger.info("placeholder for missing app %s", desktop_id)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(entry)
        shown.append(desktop_id)
    _save_cache(cache)
    return shown


# -- clicking one ----------------------------------------------------------------

def _notify(summary: str, body: str = "", icon: str = "system-software-install") -> None:
    try:
        subprocess.run(["notify-send", "--app-name=Asinux Sync", f"--icon={icon}", summary, body],
                       timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


INSTALLER = "asinux-install"


def install_app(app_id: str) -> int:
    """Install a placeholder's app from Flathub.

    Uses the Asinux graphical installer (asinux-install: confirmation,
    progress, a Launch button and its own notification); falls back to a
    plain `flatpak install` with notifications where it isn't there."""
    desktop_id = f"{app_id}.desktop"
    name = _load_cache().get(app_id, {}).get("name") or app_id
    lock_path = config_module.STATE_DIR / f"installing-{app_id}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # its installer window is already open
        installer = shutil.which(INSTALLER)
        code = _run_installer(installer, app_id) if installer else _install_plain(app_id, name)
    lock_path.unlink(missing_ok=True)
    if code == 0:
        remove(desktop_id)
    return 0 if code in (0, 2) else 1  # 2: cancelled in the installer


def _run_installer(installer: str, app_id: str) -> int:
    argv = [installer, "--system", "--remote", REMOTE]
    icon = theme_icon(app_id, current_icon_theme())  # the icon the dock will show
    if icon:
        argv += ["--icon", str(icon)]
    return subprocess.run([*argv, app_id]).returncode


def _install_plain(app_id: str, name: str) -> int:
    _notify(f"Installing {name}…", "Downloading from Flathub. This can take a while.")

    def install(scope: str) -> subprocess.CompletedProcess:
        return subprocess.run(["flatpak", "install", scope, "-y", "--noninteractive", REMOTE, app_id],
                              capture_output=True, text=True)

    # System-wide like the other Flatpaks here; per user if that's refused.
    r = install("--system")
    if r.returncode != 0:
        subprocess.run(["flatpak", "remote-add", "--user", "--if-not-exists", REMOTE,
                        "https://dl.flathub.org/repo/flathub.flatpakrepo"], capture_output=True)
        r = install("--user")
    if r.returncode != 0:
        lines = (r.stderr or r.stdout).strip().splitlines()
        _notify(f"Could not install {name}", lines[-1] if lines else f"exit code {r.returncode}",
                icon="dialog-error")
        return 1
    _notify(f"{name} installed", icon=app_id)
    subprocess.Popen(["flatpak", "run", app_id], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0
