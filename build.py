#!/usr/bin/env python3
"""Builds Audiat for the system you run this on.

    Linux:    python build.py   ->  Audiat-x86_64.AppImage
    Windows:  python build.py   ->  Audiat-windows.zip  (unzip it, run Audiat\\Audiat.exe)

Needs Python 3.10+ and an internet connection. It downloads yt-dlp, ffmpeg
and Deno (YouTube needs a JavaScript runtime) and packs them next to Audiat,
so the person using it installs nothing.

PyInstaller can't cross-compile: run this on Windows to get the .exe.
"""
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILD = HERE / "build"
CACHE = BUILD / "cache"
TOOLS = BUILD / "tools"
WINDOWS = sys.platform == "win32"

GITHUB = "https://github.com"
APPIMAGETOOL = (
    f"{GITHUB}/AppImage/appimagetool/releases/download/continuous/"
    "appimagetool-x86_64.AppImage"
)

DESKTOP_FILE = """[Desktop Entry]
Type=Application
Name=Audiat
Comment=Search and download music with yt-dlp
Exec=Audiat
Icon=audiat
Categories=AudioVideo;Audio;
Terminal=false
"""

APP_RUN = """#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/audiat/Audiat" "$@"
"""

ICON_SCRIPT = """
import sys
from PySide6 import QtGui, QtCore
image = QtGui.QImage(256, 256, QtGui.QImage.Format.Format_ARGB32)
image.fill(QtCore.Qt.GlobalColor.transparent)
p = QtGui.QPainter(image)
p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
p.setPen(QtCore.Qt.PenStyle.NoPen)
p.setBrush(QtGui.QColor("#1e2327"))
p.drawRoundedRect(8, 8, 240, 240, 48, 48)
p.setBrush(QtGui.QColor("#3ddc84"))
p.drawPolygon([QtCore.QPoint(96, 66), QtCore.QPoint(96, 190), QtCore.QPoint(196, 128)])
p.end()
image.save(sys.argv[1])
"""


def say(text):
    print(f"\n== {text}", flush=True)


def run(command, **kwargs):
    command = [str(part) for part in command]
    print("$", " ".join(command), flush=True)
    subprocess.run(command, check=True, **kwargs)


def download(url, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url}", flush=True)
    temporary = destination.with_name(destination.name + ".part")
    urllib.request.urlretrieve(url, temporary)
    temporary.replace(destination)


def make_executable(path):
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def tool_urls():
    """(file name in the package, download link, archive kind or None)."""
    latest = "releases/latest/download"

    if WINDOWS:
        return [
            ("yt-dlp.exe", f"{GITHUB}/yt-dlp/yt-dlp/{latest}/yt-dlp.exe", None),
            ("deno.exe", f"{GITHUB}/denoland/deno/{latest}/"
                         "deno-x86_64-pc-windows-msvc.zip", "zip"),
            ("ffmpeg.exe", f"{GITHUB}/BtbN/FFmpeg-Builds/releases/download/"
                           "latest/ffmpeg-master-latest-win64-lgpl.zip", "zip"),
        ]

    return [
        ("yt-dlp", f"{GITHUB}/yt-dlp/yt-dlp/{latest}/yt-dlp_linux", None),
        ("deno", f"{GITHUB}/denoland/deno/{latest}/"
                 "deno-x86_64-unknown-linux-gnu.zip", "zip"),
        ("ffmpeg", f"{GITHUB}/BtbN/FFmpeg-Builds/releases/download/latest/"
                   "ffmpeg-master-latest-linux64-lgpl.tar.xz", "tar"),
    ]


def extract_member(archive, kind, wanted, destination):
    """Copy the one file called `wanted` out of a zip / tar archive."""
    if kind == "zip":
        with zipfile.ZipFile(archive) as bundle:
            for name in bundle.namelist():
                if name.split("/")[-1] == wanted and not name.endswith("/"):
                    with bundle.open(name) as source, open(destination, "wb") as out:
                        shutil.copyfileobj(source, out)
                    return
    else:
        with tarfile.open(archive) as bundle:
            for member in bundle:
                if member.isfile() and member.name.split("/")[-1] == wanted \
                        and member.name.split("/")[-2:-1] == ["bin"]:
                    with bundle.extractfile(member) as source, open(destination, "wb") as out:
                        shutil.copyfileobj(source, out)
                    return

    raise SystemExit(f"{wanted} not found inside {archive.name}")


def fetch_tools():
    say("Getting yt-dlp, Deno and ffmpeg")
    TOOLS.mkdir(parents=True, exist_ok=True)

    for name, url, kind in tool_urls():
        target = TOOLS / name

        if kind is None:
            # yt-dlp changes often: always take the newest one.
            download(url, target)
        else:
            archive = CACHE / url.rsplit("/", 1)[1]

            if not archive.exists():
                download(url, archive)

            extract_member(archive, kind, name, target)

        make_executable(target)


def venv_python():
    environment = BUILD / "venv"

    if not environment.exists():
        say("Creating a Python environment")
        run([sys.executable, "-m", "venv", environment])

    python = environment / ("Scripts/python.exe" if WINDOWS else "bin/python")

    # PySide6-Essentials alone has no QtMultimedia: that is in Addons.
    # (Skipping the full "PySide6" package avoids ~1 GB of WebEngine.)
    run([python, "-m", "pip", "install", "--quiet",
         "PySide6-Essentials", "PySide6-Addons", "pyinstaller"])
    return python


def run_pyinstaller(python):
    say("Packaging with PyInstaller")
    command = [
        python, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--name", "Audiat",
        "--distpath", BUILD / "dist",
        "--workpath", BUILD / "work",
        "--specpath", BUILD,
    ]

    if WINDOWS:
        command.append("--windowed")  # no black console window

        if (HERE / "audiat.ico").exists():
            command += ["--icon", HERE / "audiat.ico"]

    run(command + [HERE / "main.py"])
    return BUILD / "dist" / "Audiat"


def copy_notices(folder):
    """Ship the licences next to the program."""
    folder.mkdir(parents=True, exist_ok=True)

    for name in ("LICENSE", "Third-Party"):
        source = HERE / name

        if source.is_dir():
            shutil.copytree(source, folder / name, dirs_exist_ok=True)
        elif source.is_file():
            shutil.copy2(source, folder / name)


def make_windows_zip(package):
    say("Making the Windows zip")

    for name, _url, _kind in tool_urls():
        shutil.copy2(TOOLS / name, package / name)  # next to Audiat.exe

    copy_notices(package)

    archive = shutil.make_archive(
        str(HERE / "Audiat-windows"), "zip",
        root_dir=package.parent, base_dir=package.name
    )
    print("\nDone:", archive)


def make_icon(python):
    icon = HERE / "audiat.png"

    if not icon.exists():
        say("No audiat.png found: making a placeholder icon")
        environment = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        run([python, "-c", ICON_SCRIPT, icon], env=environment)

    return icon


def make_appimage(python, package):
    say("Making the AppImage")
    appdir = BUILD / "AppDir"
    shutil.rmtree(appdir, ignore_errors=True)
    (appdir / "usr" / "bin").mkdir(parents=True)

    shutil.copytree(package, appdir / "usr" / "lib" / "audiat", symlinks=True)

    for name, _url, _kind in tool_urls():
        shutil.copy2(TOOLS / name, appdir / "usr" / "bin" / name)

    copy_notices(appdir / "usr" / "share" / "audiat")
    shutil.copy2(make_icon(python), appdir / "audiat.png")
    (appdir / "audiat.desktop").write_text(DESKTOP_FILE)

    app_run = appdir / "AppRun"
    app_run.write_text(APP_RUN)
    make_executable(app_run)

    tool = CACHE / "appimagetool"

    if not tool.exists():
        download(APPIMAGETOOL, tool)
        make_executable(tool)

    output = HERE / "Audiat-x86_64.AppImage"
    # APPIMAGE_EXTRACT_AND_RUN lets appimagetool run even without FUSE.
    environment = dict(os.environ, ARCH="x86_64", APPIMAGE_EXTRACT_AND_RUN="1")
    run([tool, appdir, output], env=environment)
    print("\nDone:", output)


def main():
    if not (HERE / "main.py").exists():
        raise SystemExit("Put build.py in the same folder as main.py.")

    fetch_tools()
    python = venv_python()
    package = run_pyinstaller(python)

    if WINDOWS:
        make_windows_zip(package)
    else:
        make_appimage(python, package)


if __name__ == "__main__":
    main()
