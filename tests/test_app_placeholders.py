from pathlib import Path

import pytest

from asinux_sync import app_placeholders as ap


@pytest.fixture
def env(tmp_path, monkeypatch):
    user = tmp_path / "user-apps"
    system = tmp_path / "system-apps"
    user.mkdir()
    system.mkdir()
    state = {"pinned": [], "flathub": {"org.ex.Missing": "Missing App"}, "lookups": []}

    def flathub_name(app_id):
        state["lookups"].append(app_id)
        return state["flathub"].get(app_id)

    monkeypatch.setattr(ap, "_user_apps_dir", lambda: user)
    monkeypatch.setattr(ap, "_app_dirs", lambda: [user, system])
    monkeypatch.setattr(ap, "_icons_dir", lambda: tmp_path / "icons")
    monkeypatch.setattr(ap, "_cache_path", lambda: tmp_path / "cache.json")
    monkeypatch.setattr(ap, "_appstream_icon", lambda app_id: None)
    monkeypatch.setattr(ap, "_icon_roots", lambda: [tmp_path / "themes"])
    monkeypatch.setattr(ap, "current_icon_theme", lambda: state["theme"])
    state["theme"] = "Adwaita"
    monkeypatch.setattr(ap, "favorites", lambda: state["pinned"])
    monkeypatch.setattr(ap, "flathub_name", flathub_name)
    state.update(user=user, system=system, icons=tmp_path / "icons")
    return state


def test_a_pinned_app_missing_here_gets_a_greyed_placeholder(env):
    (env["system"] / "org.ex.Here.desktop").write_text("[Desktop Entry]\n")
    env["pinned"] = ["org.ex.Here.desktop", "org.ex.Missing.desktop", "org.ex.NotOnFlathub.desktop"]
    assert ap.refresh(True) == ["org.ex.Missing.desktop"]
    entry = (env["user"] / "org.ex.Missing.desktop").read_text()
    assert "Name=Missing App" in entry
    assert "install-app org.ex.Missing" in entry
    assert f"{ap.PLACEHOLDER_KEY}=true" in entry
    [icon] = env["icons"].glob("org.ex.Missing-*.svg")
    assert icon.read_text().startswith("<svg")
    assert f"Icon={icon}" in entry
    assert not (env["user"] / "org.ex.NotOnFlathub.desktop").exists()
    assert not (env["user"] / "org.ex.Here.desktop").exists()


def test_flathub_is_asked_once(env):
    env["pinned"] = ["org.ex.Missing.desktop", "org.ex.NotOnFlathub.desktop"]
    ap.refresh(True)
    ap.refresh(True)
    assert sorted(env["lookups"]) == ["org.ex.Missing", "org.ex.NotOnFlathub"]


def test_placeholders_go_when_switched_off_unpinned_or_installed(env):
    env["pinned"] = ["org.ex.Missing.desktop"]
    ap.refresh(True)
    ap.refresh(False)
    assert not (env["user"] / "org.ex.Missing.desktop").exists()

    ap.refresh(True)
    env["pinned"] = []
    ap.refresh(True)
    assert not (env["user"] / "org.ex.Missing.desktop").exists()

    env["pinned"] = ["org.ex.Missing.desktop"]
    ap.refresh(True)
    (env["system"] / "org.ex.Missing.desktop").write_text("[Desktop Entry]\n")  # installed another way
    assert ap.refresh(True) == []
    assert not (env["user"] / "org.ex.Missing.desktop").exists()


def test_a_users_own_desktop_file_is_never_replaced(env):
    own = env["user"] / "org.ex.Missing.desktop"
    own.write_text("[Desktop Entry]\nName=Mine\n")
    env["pinned"] = ["org.ex.Missing.desktop"]
    ap.refresh(False)
    ap.refresh(True)
    assert own.read_text() == "[Desktop Entry]\nName=Mine\n"


def test_icon_greys_out_the_real_icon():
    svg = ap.icon_svg(b"\x89PNG fake")
    assert 'filter="url(#grey)"' in svg and "data:image/png;base64," in svg
    assert "<rect" in ap.icon_svg(None)


def make_theme(root, name, inherits=None, icons=()):
    folder = root / name
    (folder / "scalable/apps").mkdir(parents=True)
    (folder / "48x48/apps").mkdir(parents=True)
    lines = ["[Icon Theme]", f"Name={name}", "Directories=48x48/apps,scalable/apps"]
    if inherits:
        lines.append(f"Inherits={inherits}")
    (folder / "index.theme").write_text("\n".join(lines) + "\n")
    for icon in icons:
        (folder / icon).write_text(f"<svg id='{name}'/>")


def test_the_icon_comes_from_the_users_icon_theme_and_follows_changes(env, tmp_path):
    themes = tmp_path / "themes"
    make_theme(themes, "Hatter", icons=["scalable/apps/org.ex.Missing.svg", "48x48/apps/org.ex.Missing.svg"])
    make_theme(themes, "Hatter-Purple", inherits="Hatter")
    make_theme(themes, "Other", icons=["48x48/apps/org.ex.Missing.svg"])
    assert ap.theme_icon("org.ex.Missing", "Hatter-Purple") == themes / "Hatter/scalable/apps/org.ex.Missing.svg"
    assert ap.theme_icon("org.ex.Nope", "Hatter-Purple") is None

    env["pinned"] = ["org.ex.Missing.desktop"]
    env["theme"] = "Hatter-Purple"
    ap.refresh(True)
    [first] = env["icons"].glob("org.ex.Missing-*.svg")
    assert "data:image/svg+xml;base64," in first.read_text()

    env["theme"] = "Other"
    ap.refresh(True)
    [second] = env["icons"].glob("org.ex.Missing-*.svg")
    assert second != first  # new path: the Shell can't keep the old picture
    assert f"Icon={second}" in (env["user"] / "org.ex.Missing.desktop").read_text()

    ap.refresh(False)
    assert list(env["icons"].glob("org.ex.Missing*")) == []


def test_clicking_opens_the_asinux_installer_and_drops_the_placeholder(env, monkeypatch):
    env["pinned"] = ["org.ex.Missing.desktop"]
    ap.refresh(True)
    calls = []
    monkeypatch.setattr(ap.shutil, "which", lambda name: "/usr/local/bin/asinux-install")
    monkeypatch.setattr(ap.config_module, "STATE_DIR", env["icons"].parent / "state")

    def run(argv, **kw):
        calls.append(argv)
        return ap.subprocess.CompletedProcess(argv, env["exit"])
    monkeypatch.setattr(ap.subprocess, "run", run)

    env["exit"] = 2  # cancelled: the placeholder stays
    assert ap.install_app("org.ex.Missing") == 0
    assert calls[-1][0] == "/usr/local/bin/asinux-install"
    assert calls[-1][-1] == "org.ex.Missing" and "--system" in calls[-1]
    assert (env["user"] / "org.ex.Missing.desktop").exists()

    env["exit"] = 0
    assert ap.install_app("org.ex.Missing") == 0
    assert not (env["user"] / "org.ex.Missing.desktop").exists()
