import os
import re
import sys
import html
import json
import shutil
import threading
import subprocess
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

from PySide6 import QtCore, QtWidgets, QtMultimedia


APP_NAME = "Audiat"
SETTINGS = QtCore.QSettings("Audiat", "Audiat")

URL_RE = re.compile(r"^https?://", re.IGNORECASE)
PROGRESS_RE = re.compile(r"AUDIAT_PROGRESS:\s*([\d.]+)%")
UPDATE_HINT = (
    "\n\nTip: most download failures are fixed by updating yt-dlp."
)

# Spotify import settings
SPOTIFY_BASE = "https://open.spotify.com"
SPOTIFY_ID_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?"
    r"(?:user/[^/\s]+/)?playlist/|spotify:playlist:)([A-Za-z0-9]{22})",
    re.IGNORECASE
)
SPOTIFY_LIST_NOTE_AT = 50   # Spotify's public page stops at 50-100 tracks
SPOTIFY_PAGE_CHANGED = (
    "Couldn't read that playlist. Make sure it is public. "
    "If it is, Spotify may have changed its web page."
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) "
    "Gecko/20100101 Firefox/128.0"
    if os.name == "nt" else
    "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
)

# Windows: stop a console window flashing up for every yt-dlp / ffmpeg run
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
EXE_SUFFIX = ".exe" if os.name == "nt" else ""

# Matching Spotify tracks to YouTube videos
SEARCH_RESULTS = 5      # YouTube results looked at per song
MATCH_WORKERS = 4       # searches running at the same time
LENGTH_TOLERANCE = 10   # seconds of difference still counted as a match


# -------------------------
# Finding programs
# -------------------------

def default_music_folder():
    """The system Music folder (follows OneDrive redirects on Windows)."""
    folder = QtCore.QStandardPaths.writableLocation(
        QtCore.QStandardPaths.StandardLocation.MusicLocation
    )
    return folder or str(Path.home() / "Music")


def bundled_folders():
    """Folders where an installed Audiat keeps its own yt-dlp and ffmpeg."""
    folders = []

    appdir = os.environ.get("APPDIR")  # Linux AppImage

    if appdir:
        folders.append(os.path.join(appdir, "usr", "bin"))

    if getattr(sys, "frozen", False):  # Windows .exe made with PyInstaller
        folders.append(getattr(sys, "_MEIPASS", ""))
        folders.append(os.path.dirname(sys.executable))

    return [folder for folder in folders if folder]


def find_program(name):
    """Look in Audiat's own folders first, then on PATH."""
    for folder in bundled_folders():
        path = os.path.join(folder, name + EXE_SUFFIX)

        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path

    return shutil.which(name)


def ytdlp_command():
    executable = find_program("yt-dlp")

    if executable:
        command = [executable]
    elif getattr(sys, "frozen", False):
        # In a packaged app sys.executable is Audiat itself, so
        # "-m yt_dlp" would open a second Audiat window. Fail clearly.
        command = ["yt-dlp"]
    else:
        command = [sys.executable, "-m", "yt_dlp"]

    # YouTube downloads need a JavaScript runtime (Deno). Point yt-dlp at
    # the one packaged with Audiat, if there is one.
    deno = find_program("deno")

    if deno:
        command += ["--js-runtimes", f"deno:{deno}"]

    return command


def ffmpeg_args():
    executable = find_program("ffmpeg")

    if executable:
        return ["--ffmpeg-location", executable]

    return []


def stop_process(process, force=False):
    """End a command and, on Windows, everything it started (ffmpeg)."""
    if process.poll() is not None:
        return

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
                timeout=10
            )
            return
        except (OSError, subprocess.TimeoutExpired):
            pass  # fall back to the plain stop below

    if force:
        process.kill()
    else:
        process.terminate()


def spawn(command):
    """Start a command and read its output (errors included) as text."""
    environment = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")

    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        creationflags=NO_WINDOW
    )


# -------------------------
# Spotify playlists (no login needed)
# -------------------------
#
# Spotify's official API no longer lets an app read arbitrary playlists
# without a developer account and a login, so Audiat reads the public
# "embed" page that Spotify serves for every public playlist instead.
# That page is undocumented and can change, which is why every failure
# here gives a plain message instead of a crash.

def looks_like_spotify(text):
    if text.lower().startswith("spotify:"):
        return True

    if not URL_RE.match(text):
        return False

    host = (urlparse(text).hostname or "").lower()
    return host.endswith(("spotify.com", "spotify.link", "spoti.fi"))


def spotify_playlist_id(text):
    match = SPOTIFY_ID_RE.search(text)
    return match.group(1) if match else None


def clean_artists(subtitle):
    parts = str(subtitle or "").replace("\u00a0", " ").split(",")
    return ", ".join(part.strip() for part in parts if part.strip())


def parse_spotify_embed(page):
    marker = page.find('id="__NEXT_DATA__"')
    start = page.find(">", marker) + 1 if marker >= 0 else 0
    end = page.find("</script>", start) if start else -1

    if end < 0:
        raise RuntimeError(SPOTIFY_PAGE_CHANGED)

    try:
        data = json.loads(page[start:end])
        entity = data["props"]["pageProps"]["state"]["data"]["entity"]
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(SPOTIFY_PAGE_CHANGED)

    if not isinstance(entity, dict):
        raise RuntimeError(SPOTIFY_PAGE_CHANGED)

    tracks = []

    for item in entity.get("trackList") or []:
        if not isinstance(item, dict):
            continue

        title = str(item.get("title") or "").strip()
        uri = str(item.get("uri") or "")

        if not title or (uri and not uri.startswith("spotify:track:")):
            continue

        duration = item.get("duration")

        if not isinstance(duration, (int, float)) or duration <= 0:
            duration = None
        else:
            duration = duration / 1000  # Spotify gives milliseconds

        tracks.append({
            "title": title,
            "artist": clean_artists(item.get("subtitle")),
            "duration": duration
        })

    name = entity.get("name") or entity.get("title") or "Spotify playlist"

    return {"name": str(name), "tracks": tracks}


def fetch_spotify_playlist(playlist_id, base=SPOTIFY_BASE):
    request = urllib.request.Request(
        f"{base}/embed/playlist/{playlist_id}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9"
        }
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            page = response.read(8 * 1024 * 1024).decode(
                "utf-8", errors="replace"
            )
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise RuntimeError("Spotify couldn't find that playlist.")

        raise RuntimeError(f"Spotify returned an error ({error.code}).")
    except (urllib.error.URLError, OSError) as error:
        raise RuntimeError(f"Couldn't reach Spotify: {error}")

    return parse_spotify_embed(page)


# -------------------------
# YouTube / YouTube Music playlists
# -------------------------

def looks_like_youtube_music(text):
    """Recognize YouTube Music links and regular YouTube playlist URLs."""
    if not URL_RE.match(text):
        return False

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if host not in {
        "music.youtube.com", "youtube.com", "www.youtube.com",
        "m.youtube.com", "youtu.be"
    }:
        return False

    # YouTube Music URLs are playlist imports. Also accept regular YouTube
    # playlist URLs so users can paste either form into the same workflow.
    return host == "music.youtube.com" or bool(
        re.search(r"(?:^|[?&])list=", parsed.query)
    )


def fetch_youtube_playlist(url):
    """Read playlist track metadata through Audiat's bundled yt-dlp."""
    command = ytdlp_command() + [
        "--dump-single-json",
        "--flat-playlist",
        "--no-warnings",
        "--ignore-errors",
        url,
    ]

    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            check=False,
            env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"),
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("YouTube took too long to respond. Try again.")
    except OSError as error:
        raise RuntimeError(f"Couldn't start yt-dlp: {error}")

    if result.returncode != 0 and not result.stdout.strip():
        detail = result.stderr.strip().splitlines()
        message = detail[-1] if detail else "yt-dlp couldn't read that playlist."
        raise RuntimeError(message)

    try:
        info = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise RuntimeError(
            "Couldn't read that YouTube playlist. Try updating yt-dlp."
        )

    if not isinstance(info, dict):
        raise RuntimeError("YouTube returned invalid playlist information.")

    entries = info.get("entries") or []
    tracks = []

    for entry in entries:
        if not isinstance(entry, dict):
            continue

        title = str(entry.get("track") or entry.get("title") or "").strip()
        if not title:
            continue

        artist = (
            entry.get("artist")
            or entry.get("artists")
            or entry.get("creator")
            or entry.get("uploader")
            or entry.get("channel")
            or ""
        )
        if isinstance(artist, (list, tuple)):
            artist = ", ".join(str(name) for name in artist if name)
        artist = str(artist).strip()

        # Some flat playlist entries expose only a video title such as
        # "Artist - Track". Split that common format when no artist exists.
        if not artist and " - " in title:
            possible_artist, possible_title = title.split(" - ", 1)
            if possible_artist.strip() and possible_title.strip():
                artist, title = possible_artist.strip(), possible_title.strip()

        duration = entry.get("duration")
        if not isinstance(duration, (int, float)) or duration <= 0:
            duration = None

        tracks.append({
            "title": title,
            "artist": artist,
            "duration": duration,
        })

    if not tracks:
        raise RuntimeError(
            "That playlist has no readable songs. It may be private, "
            "unavailable, or yt-dlp may need updating."
        )

    return {
        "name": str(info.get("title") or "YouTube Music Playlist"),
        "tracks": tracks,
    }


# -------------------------
# Matching songs to YouTube
# -------------------------

WINDOWS_RESERVED = re.compile(
    r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", re.IGNORECASE
)


def safe_filename(text):
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    text = text[:150] or "track"

    if WINDOWS_RESERVED.match(text):
        text = "_" + text  # Windows can't make a file called CON, NUL...

    return text


def track_stem(track):
    if track["artist"]:
        return safe_filename(f"{track['artist']} - {track['title']}")

    return safe_filename(track["title"])


def match_query(track):
    if track["artist"]:
        return f"{track['artist']} - {track['title']} audio"

    return f"{track['title']} audio"


def choose_candidate(candidates, wanted_seconds):
    """Pick the YouTube result whose length is closest to the song's."""
    if not candidates:
        return None

    if wanted_seconds is None:
        return 0

    best, best_gap = 0, None

    for index, candidate in enumerate(candidates):
        duration = candidate.get("duration")

        if duration is None:
            continue

        gap = abs(duration - wanted_seconds)

        if gap <= LENGTH_TOLERANCE:
            return index  # earliest result that is the right length

        if best_gap is None or gap < best_gap:
            best, best_gap = index, gap

    return best


def match_status(wanted_seconds, candidate):
    if candidate is None:
        return "No match found"

    duration = candidate.get("duration")

    if wanted_seconds is None or duration is None:
        return "Check: can't compare length"

    gap = abs(duration - wanted_seconds)

    if gap <= LENGTH_TOLERANCE:
        return "OK"

    return f"Check: length differs by {int(gap)}s"


# -------------------------
# Background jobs
# -------------------------

def error_text(lines):
    errors = [line for line in lines if line.startswith("ERROR")]

    if errors:
        return errors[-1]

    return "\n".join(lines[-10:]) or "yt-dlp failed."


class YtDlpJob(QtCore.QThread):
    """Runs one yt-dlp command. Can be cancelled at any time."""

    line = QtCore.Signal(str)
    succeeded = QtCore.Signal(list)
    failed = QtCore.Signal(str)
    cancelled = QtCore.Signal()

    def __init__(self, arguments, parent=None):
        super().__init__(parent)
        self.command = ytdlp_command() + ffmpeg_args() + arguments
        self.process = None
        self.was_cancelled = False

    def cancel(self):
        self.was_cancelled = True

        if self.process:
            stop_process(self.process)

    def run(self):
        lines = []

        try:
            self.process = spawn(self.command)

            if self.was_cancelled:
                stop_process(self.process)

            for raw in self.process.stdout:
                text = raw.rstrip()
                self.line.emit(text)

                if not PROGRESS_RE.search(text):
                    lines.append(text)

            code = self.process.wait()
        except Exception as error:
            self.failed.emit(str(error))
            return

        if self.was_cancelled:
            self.cancelled.emit()
        elif code:
            self.failed.emit(error_text(lines))
        else:
            self.succeeded.emit(lines)


class FunctionJob(QtCore.QThread):
    """Runs one ordinary function in the background."""

    succeeded = QtCore.Signal(object)
    failed = QtCore.Signal(str)
    cancelled = QtCore.Signal()

    def __init__(self, parent, function, *arguments):
        super().__init__(parent)
        self.function = function
        self.arguments = arguments
        self.was_cancelled = False

    def cancel(self):
        self.was_cancelled = True  # the result is simply ignored

    def run(self):
        try:
            result = self.function(*self.arguments)
        except Exception as error:
            result = error

        if self.was_cancelled:
            self.cancelled.emit()
        elif isinstance(result, Exception):
            self.failed.emit(str(result))
        else:
            self.succeeded.emit(result)


class MatchJob(QtCore.QThread):
    """Searches YouTube for every playlist track, a few at a time."""

    progress = QtCore.Signal(int, int)
    succeeded = QtCore.Signal(list)   # one candidate list per track
    failed = QtCore.Signal(str)
    cancelled = QtCore.Signal()

    def __init__(self, tracks, parent=None):
        super().__init__(parent)
        self.tracks = tracks
        self.processes = set()
        self.lock = threading.Lock()
        self.was_cancelled = False

    def cancel(self):
        self.was_cancelled = True

        with self.lock:
            for process in list(self.processes):
                stop_process(process)

    def search_one(self, track):
        """Returns (candidates, error text or None)."""
        if self.was_cancelled:
            return [], "Cancelled."

        command = ytdlp_command() + [
            "--dump-json",
            "--flat-playlist",
            f"ytsearch{SEARCH_RESULTS}:{match_query(track)}"
        ]

        try:
            process = spawn(command)

            with self.lock:
                self.processes.add(process)

            try:
                output, _ = process.communicate(timeout=90)
            except subprocess.TimeoutExpired:
                stop_process(process, force=True)
                process.communicate()
                return [], "Search timed out."
            finally:
                with self.lock:
                    self.processes.discard(process)
        except Exception as error:
            return [], str(error)

        lines = output.splitlines()

        if process.returncode:
            return [], error_text(lines)

        return parse_search(lines), None

    def run(self):
        total = len(self.tracks)
        results = [[] for _ in self.tracks]
        errors = []
        done = 0

        with ThreadPoolExecutor(max_workers=MATCH_WORKERS) as pool:
            futures = {
                pool.submit(self.search_one, track): index
                for index, track in enumerate(self.tracks)
            }

            for future in as_completed(futures):
                candidates, error = future.result()
                results[futures[future]] = candidates

                if error:
                    errors.append(error)

                done += 1
                self.progress.emit(done, total)

        if self.was_cancelled:
            self.cancelled.emit()
        elif total and len(errors) == total:
            self.failed.emit(errors[0])  # everything failed: not a fluke
        else:
            self.succeeded.emit(results)


def search_arguments(query):
    return ["--dump-json", "--flat-playlist", f"ytsearch10:{query}"]


def parse_search(lines):
    videos = []

    for text in lines:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue

        video_id = data.get("id")

        if not video_id:
            continue

        url = data.get("webpage_url") or data.get("url") or ""

        if not URL_RE.match(url):
            url = f"https://www.youtube.com/watch?v={video_id}"

        duration = data.get("duration")

        videos.append({
            "title": data.get("title", "Unknown title"),
            "url": url,
            "duration": duration if isinstance(duration, (int, float)) else None,
            "channel": data.get("channel") or data.get("uploader") or ""
        })

    return videos


def download_arguments(url, directory, name=None):
    if name:
        template = name.replace("%", "%%") + ".%(ext)s"
    else:
        template = "%(title)s.%(ext)s"

    return [
        "--no-playlist",
        "--playlist-items", "1",
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "--newline",
        "--progress",
        "--progress-template",
        "download:AUDIAT_PROGRESS:%(progress._percent_str)s",
        "--print", "after_move:filepath",
        "-o", str(Path(directory) / template),
        url
    ]


def format_time(milliseconds):
    seconds = max(0, int(milliseconds // 1000))
    return f"{seconds // 60}:{seconds % 60:02d}"


# -------------------------
# Playlist review window
# -------------------------

class ReviewDialog(QtWidgets.QDialog):
    """Shows every playlist song next to its YouTube match to approve."""

    def __init__(self, playlist_name, rows, parent=None):
        super().__init__(parent)

        self.setWindowTitle("Review playlist")
        self.resize(900, 600)

        self.rows = rows
        self.combos = []
        self.status_items = []
        self.check_items = []

        layout = QtWidgets.QVBoxLayout(self)

        intro = QtWidgets.QLabel(
            f"<b>{html.escape(playlist_name)}</b><br>"
            "Only checked songs are downloaded. Songs marked \"Check\" "
            "have a different length than the Spotify song, so they may "
            "be the wrong version. Use the middle column to pick a "
            "different YouTube result."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        if len(rows) >= SPOTIFY_LIST_NOTE_AT:
            note = QtWidgets.QLabel(
                "Note: Spotify only shares the first 50 to 100 songs of a "
                "playlist, so a longer playlist may be missing songs."
            )
            note.setWordWrap(True)
            layout.addWidget(note)

        self.table = QtWidgets.QTableWidget(len(rows), 3)
        self.table.setHorizontalHeaderLabels(
            ["Spotify song", "YouTube match", "Check"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.NoSelection
        )

        header = self.table.horizontalHeader()
        stretch = QtWidgets.QHeaderView.ResizeMode.Stretch
        contents = QtWidgets.QHeaderView.ResizeMode.ResizeToContents
        header.setSectionResizeMode(0, stretch)
        header.setSectionResizeMode(1, stretch)
        header.setSectionResizeMode(2, contents)

        for index, row in enumerate(rows):
            self.add_row(index, row)

        self.table.itemChanged.connect(self.update_count)
        layout.addWidget(self.table)

        buttons = QtWidgets.QHBoxLayout()

        check_all = QtWidgets.QPushButton("Check all")
        check_all.clicked.connect(
            lambda: self.set_all(QtCore.Qt.CheckState.Checked)
        )
        uncheck_all = QtWidgets.QPushButton("Uncheck all")
        uncheck_all.clicked.connect(
            lambda: self.set_all(QtCore.Qt.CheckState.Unchecked)
        )

        self.download_button = QtWidgets.QPushButton("Download")
        self.download_button.clicked.connect(self.accept)
        cancel_button = QtWidgets.QPushButton("Cancel")
        cancel_button.clicked.connect(self.reject)

        buttons.addWidget(check_all)
        buttons.addWidget(uncheck_all)
        buttons.addStretch()
        buttons.addWidget(cancel_button)
        buttons.addWidget(self.download_button)
        layout.addLayout(buttons)

        self.update_count()

    def add_row(self, index, row):
        track = row["track"]
        candidates = row["candidates"]
        wanted = track["duration"]

        length = "" if wanted is None else f" ({format_time(wanted * 1000)})"
        label = (
            f"{track['artist']} - {track['title']}{length}"
            if track["artist"] else f"{track['title']}{length}"
        )

        spotify_item = QtWidgets.QTableWidgetItem(label)
        spotify_item.setToolTip(label)
        flags = QtCore.Qt.ItemFlag.ItemIsEnabled

        combo = QtWidgets.QComboBox()

        if candidates:
            for candidate in candidates:
                combo.addItem(self.candidate_label(candidate))

            combo.setCurrentIndex(choose_candidate(candidates, wanted))
            flags |= QtCore.Qt.ItemFlag.ItemIsUserCheckable
        else:
            combo.addItem("(no match found)")
            combo.setEnabled(False)

        spotify_item.setFlags(flags)

        status_item = QtWidgets.QTableWidgetItem()
        status_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

        self.table.setItem(index, 0, spotify_item)
        self.table.setCellWidget(index, 1, combo)
        self.table.setItem(index, 2, status_item)

        self.combos.append(combo)
        self.status_items.append(status_item)
        self.check_items.append(spotify_item)

        self.refresh_status(index)

        if candidates:
            ok = (
                match_status(wanted, self.current_candidate(index)) == "OK"
                and not row["existing"]
            )
            spotify_item.setCheckState(
                QtCore.Qt.CheckState.Checked if ok
                else QtCore.Qt.CheckState.Unchecked
            )

        combo.currentIndexChanged.connect(
            lambda _value, i=index: self.refresh_status(i)
        )

    @staticmethod
    def candidate_label(candidate):
        duration = candidate.get("duration")
        length = "?" if duration is None else format_time(duration * 1000)
        channel = f" - {candidate['channel']}" if candidate.get("channel") else ""
        return f"{candidate['title']}  [{length}]{channel}"

    def current_candidate(self, index):
        candidates = self.rows[index]["candidates"]

        if not candidates:
            return None

        return candidates[self.combos[index].currentIndex()]

    def refresh_status(self, index):
        row = self.rows[index]

        if row["existing"]:
            text = "Already downloaded"
        else:
            text = match_status(
                row["track"]["duration"], self.current_candidate(index)
            )

        self.status_items[index].setText(text)

    def set_all(self, state):
        for item in self.check_items:
            if item.flags() & QtCore.Qt.ItemFlag.ItemIsUserCheckable:
                item.setCheckState(state)

    def update_count(self, *_ignored):
        count = len(self.selected())
        self.download_button.setText(f"Download {count} selected")
        self.download_button.setEnabled(count > 0)

    def selected(self):
        """The approved songs as (file name, YouTube link) pairs."""
        chosen, seen = [], set()

        for index, row in enumerate(self.rows):
            item = self.check_items[index]

            if item.checkState() != QtCore.Qt.CheckState.Checked:
                continue

            stem = track_stem(row["track"])

            if stem in seen:
                continue  # same song listed twice

            seen.add(stem)
            chosen.append((stem, self.current_candidate(index)["url"]))

        return chosen


# -------------------------
# Main window
# -------------------------

class Audiat(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()

        self.setWindowTitle(APP_NAME)
        self.resize(650, 520)

        self.download_directory = SETTINGS.value(
            "download_directory",
            default_music_folder()
        )

        self.job = None
        self.after_job = None       # what to do once the current job ends
        self.current_path = None

        self.playlist = None        # Playlist currently being imported
        self.match_results = None
        self.queue = []             # (file name, link) still to download
        self.queue_total = 0
        self.queue_done = 0
        self.queue_failed = []
        self.queue_prefix = ""
        self.current_name = ""

        self.build_ui()
        self.build_player()
        self.update_directory()
        self.refresh_library()

        if not find_program("ffmpeg"):
            self.status.setText(
                "ffmpeg not found. Downloads need it to make MP3s."
            )

    # ---- layout ----

    def build_ui(self):
        layout = QtWidgets.QVBoxLayout(self)

        self.tabs = QtWidgets.QTabWidget()
        layout.addWidget(self.tabs)

        # Download tab
        download_tab = QtWidgets.QWidget()
        download_layout = QtWidgets.QVBoxLayout(download_tab)

        search_layout = QtWidgets.QHBoxLayout()

        self.search_input = QtWidgets.QLineEdit()
        self.search_input.setPlaceholderText(
            "Search YouTube, or paste a YouTube link or Spotify / YouTube Music playlist..."
        )
        self.search_input.returnPressed.connect(self.search)

        self.search_button = QtWidgets.QPushButton("Search")
        self.search_button.clicked.connect(self.search)

        search_layout.addWidget(self.search_input)
        search_layout.addWidget(self.search_button)
        download_layout.addLayout(search_layout)

        self.results_list = QtWidgets.QListWidget()
        self.results_list.itemDoubleClicked.connect(
            lambda item: self.download()
        )
        download_layout.addWidget(self.results_list)

        self.directory_label = QtWidgets.QLabel()
        download_layout.addWidget(self.directory_label)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        download_layout.addWidget(self.progress)

        buttons = QtWidgets.QHBoxLayout()

        self.download_button = QtWidgets.QPushButton("Download MP3")
        self.download_button.clicked.connect(self.download)

        self.cancel_button = QtWidgets.QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_job)

        buttons.addWidget(self.download_button)
        buttons.addWidget(self.cancel_button)
        download_layout.addLayout(buttons)

        self.directory_button = QtWidgets.QPushButton("Choose Directory")
        self.directory_button.clicked.connect(self.choose_directory)
        download_layout.addWidget(self.directory_button)

        self.tabs.addTab(download_tab, "Download")

        # Player tab
        player_tab = QtWidgets.QWidget()
        player_layout = QtWidgets.QVBoxLayout(player_tab)

        self.library = QtWidgets.QListWidget()
        self.library.itemDoubleClicked.connect(self.play_item)
        player_layout.addWidget(self.library)

        refresh_button = QtWidgets.QPushButton("Refresh Library")
        refresh_button.clicked.connect(lambda: self.refresh_library())
        player_layout.addWidget(refresh_button)

        seek_layout = QtWidgets.QHBoxLayout()

        self.time_label = QtWidgets.QLabel("0:00")
        self.seek_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.sliderMoved.connect(self.seek)
        self.length_label = QtWidgets.QLabel("0:00")

        seek_layout.addWidget(self.time_label)
        seek_layout.addWidget(self.seek_slider)
        seek_layout.addWidget(self.length_label)
        player_layout.addLayout(seek_layout)

        controls = QtWidgets.QHBoxLayout()

        play_button = QtWidgets.QPushButton("Play")
        pause_button = QtWidgets.QPushButton("Pause")
        stop_button = QtWidgets.QPushButton("Stop")

        play_button.clicked.connect(self.play_selected)
        pause_button.clicked.connect(lambda: self.player.pause())
        stop_button.clicked.connect(lambda: self.player.stop())

        controls.addWidget(play_button)
        controls.addWidget(pause_button)
        controls.addWidget(stop_button)

        controls.addWidget(QtWidgets.QLabel("Volume"))
        self.volume_slider = QtWidgets.QSlider(
            QtCore.Qt.Orientation.Horizontal
        )
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setMaximumWidth(120)
        controls.addWidget(self.volume_slider)

        player_layout.addLayout(controls)
        self.tabs.addTab(player_tab, "Player")

        self.status = QtWidgets.QLabel("Ready")
        layout.addWidget(self.status)

    # ---- player (Qt Multimedia, no external player needed) ----

    def build_player(self):
        self.player = QtMultimedia.QMediaPlayer(self)
        self.audio = QtMultimedia.QAudioOutput(self)
        self.player.setAudioOutput(self.audio)

        volume = int(SETTINGS.value("volume", 80))
        self.volume_slider.setValue(volume)
        self.audio.setVolume(volume / 100)
        self.volume_slider.valueChanged.connect(self.set_volume)

        self.player.positionChanged.connect(self.position_changed)
        self.player.durationChanged.connect(self.duration_changed)
        self.player.mediaStatusChanged.connect(self.media_status_changed)
        self.player.errorOccurred.connect(self.player_error)

    def set_volume(self, value):
        self.audio.setVolume(value / 100)
        SETTINGS.setValue("volume", value)

    def seek(self, position):
        self.player.setPosition(position)

    def position_changed(self, position):
        if not self.seek_slider.isSliderDown():
            self.seek_slider.setValue(position)

        self.time_label.setText(format_time(position))

    def duration_changed(self, duration):
        self.seek_slider.setRange(0, duration)
        self.length_label.setText(format_time(duration))

    def media_status_changed(self, status):
        if status == QtMultimedia.QMediaPlayer.MediaStatus.EndOfMedia:
            self.play_next()

    def player_error(self, error, message):
        self.status.setText(f"Playback error: {message}")

    def play_item(self, item):
        path = item.data(QtCore.Qt.ItemDataRole.UserRole)

        if not path or not os.path.isfile(path):
            return

        if path != self.current_path:
            self.current_path = path
            self.player.setSource(QtCore.QUrl.fromLocalFile(path))

        self.player.play()
        self.status.setText(f"Playing: {item.text()}")

    def play_selected(self):
        item = self.library.currentItem()

        if item:
            self.play_item(item)

    def play_next(self):
        row = self.library.currentRow() + 1

        if row < self.library.count():
            self.library.setCurrentRow(row)
            self.play_item(self.library.item(row))

    # ---- library ----

    def update_directory(self):
        self.directory_label.setText(
            f"Download directory: {self.download_directory}"
        )

    def choose_directory(self):
        directory = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "Choose Download Directory",
            self.download_directory
        )

        if directory:
            self.download_directory = directory
            SETTINGS.setValue("download_directory", directory)
            self.update_directory()
            self.refresh_library()

    def refresh_library(self, select=None):
        self.library.clear()

        directory = Path(self.download_directory)

        if not directory.is_dir():
            return

        files = [
            f for f in directory.iterdir()
            if f.is_file() and f.suffix.lower() == ".mp3"
        ]

        for file in sorted(files, key=lambda f: f.name.lower()):
            item = QtWidgets.QListWidgetItem(file.name)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, str(file))
            self.library.addItem(item)

            if select and os.path.abspath(select) == os.path.abspath(file):
                self.library.setCurrentItem(item)

    # ---- jobs ----
    #
    # One job runs at a time. A job that needs a follow-up step (for
    # example "now match the songs") sets self.after_job; it runs as soon
    # as the finished job has been cleaned up.

    def attach_job(self, job, on_success, on_failure=None,
                   show_progress=False):
        self.job = job
        job.succeeded.connect(on_success)
        job.failed.connect(on_failure or self.job_failed)
        job.cancelled.connect(self.job_cancelled)
        job.finished.connect(self.job_finished)

        if show_progress and isinstance(job, YtDlpJob):
            job.line.connect(self.handle_line)

        if isinstance(job, MatchJob):
            job.progress.connect(self.match_progress)

        self.progress.setValue(0)
        self.progress.setVisible(show_progress)
        self.set_busy(True)
        job.start()

    def start_job(self, arguments, on_success, show_progress=False):
        if self.job:
            return

        self.attach_job(
            YtDlpJob(arguments, self),
            on_success,
            show_progress=show_progress
        )

    def set_busy(self, busy):
        self.search_button.setEnabled(not busy)
        self.download_button.setEnabled(not busy)
        self.directory_button.setEnabled(not busy)
        self.cancel_button.setEnabled(busy)

    def cancel_job(self):
        self.queue.clear()

        if self.job:
            self.status.setText("Cancelling...")
            self.job.cancel()

    def job_finished(self):
        self.job.deleteLater()
        self.job = None

        step, self.after_job = self.after_job, None

        if step:
            step()
            return

        self.set_busy(False)
        self.progress.setVisible(False)

    def job_failed(self, message):
        self.status.setText("Error")

        hint = UPDATE_HINT if isinstance(
            self.job, (YtDlpJob, MatchJob)
        ) else ""

        QtWidgets.QMessageBox.critical(self, APP_NAME, message + hint)

    def job_cancelled(self):
        self.status.setText("Cancelled")

        if self.queue_total:
            self.after_job = self.next_in_queue  # wraps the queue up

    def handle_line(self, text):
        match = PROGRESS_RE.search(text)

        if not match:
            return

        percent = int(float(match.group(1)))
        self.progress.setValue(percent)

        if percent >= 100:
            self.status.setText(f"{self.queue_prefix}Converting to MP3...")
        else:
            self.status.setText(
                f"{self.queue_prefix}Downloading... {percent}%"
            )

    # ---- search / download ----

    def search(self):
        if self.job:
            return

        query = self.search_input.text().strip()

        if not query:
            return

        if looks_like_spotify(query):
            self.import_spotify(query)
            return

        if looks_like_youtube_music(query):
            self.import_youtube_playlist(query)
            return

        if URL_RE.match(query):
            self.start_download(query)
            return

        self.results_list.clear()
        self.status.setText("Searching...")

        self.start_job(search_arguments(query), self.show_results)

    def show_results(self, lines):
        videos = parse_search(lines)

        self.results_list.clear()

        for video in videos:
            item = QtWidgets.QListWidgetItem(video["title"])
            item.setData(QtCore.Qt.ItemDataRole.UserRole, video["url"])
            self.results_list.addItem(item)

        self.status.setText(f"Found {len(videos)} results")

    def download(self):
        if self.job:
            return

        item = self.results_list.currentItem()

        if not item:
            QtWidgets.QMessageBox.information(
                self, APP_NAME, "Select a video first."
            )
            return

        self.start_download(item.data(QtCore.Qt.ItemDataRole.UserRole))

    def start_download(self, url):
        Path(self.download_directory).mkdir(parents=True, exist_ok=True)

        self.start_job(
            download_arguments(url, self.download_directory),
            self.download_finished,
            show_progress=True
        )

    def download_finished(self, lines):
        # --print after_move:filepath gives the final file path.
        paths = [line for line in lines if os.path.isfile(line)]
        path = paths[-1] if paths else None

        self.refresh_library(select=path)

        if path:
            self.status.setText(f"Downloaded: {os.path.basename(path)}")
        else:
            self.status.setText("Download complete!")

    # ---- Playlist import (Spotify / YouTube Music) ----
    #
    # 1. read the playlist  2. find each song on YouTube
    # 3. you review the matches  4. approved songs download one by one

    def import_spotify(self, text):
        playlist_id = spotify_playlist_id(text)

        if not playlist_id:
            QtWidgets.QMessageBox.information(
                self,
                APP_NAME,
                "Audiat can import Spotify playlist links "
                "(open.spotify.com/playlist/...).\n\n"
                "Short links from the Share button (spotify.link) don't "
                "work: open the link in a browser and copy the address "
                "from there."
            )
            return

        self.status.setText("Reading Spotify playlist...")

        job = FunctionJob(self, fetch_spotify_playlist, playlist_id)
        self.attach_job(job, self.spotify_fetched)

    def spotify_fetched(self, playlist):
        if not playlist["tracks"]:
            self.status.setText("That playlist has no readable songs.")
            return

        self.playlist = playlist
        self.after_job = self.start_matching


    def import_youtube_playlist(self, url):
        self.status.setText("Reading YouTube Music playlist...")
        job = FunctionJob(self, fetch_youtube_playlist, url)
        self.attach_job(job, self.youtube_playlist_fetched)

    def youtube_playlist_fetched(self, playlist):
        if not playlist["tracks"]:
            self.status.setText("That playlist has no readable songs.")
            return

        self.playlist = playlist
        self.after_job = self.start_matching

    def start_matching(self):
        count = len(self.playlist["tracks"])
        self.status.setText(f"Matching {count} songs on YouTube...")

        job = MatchJob(self.playlist["tracks"], self)
        self.attach_job(job, self.matching_done, show_progress=True)

    def match_progress(self, done, total):
        self.progress.setValue(int(done * 100 / max(total, 1)))
        self.status.setText(f"Matching songs on YouTube... {done}/{total}")

    def matching_done(self, results):
        self.match_results = results
        self.after_job = self.review_playlist

    def review_playlist(self):
        self.set_busy(False)
        self.progress.setVisible(False)

        rows = []

        for track, candidates in zip(
            self.playlist["tracks"], self.match_results
        ):
            existing = (
                Path(self.download_directory) / f"{track_stem(track)}.mp3"
            ).exists()

            rows.append({
                "track": track,
                "candidates": candidates,
                "existing": existing
            })

        dialog = ReviewDialog(self.playlist["name"], rows, self)

        if not dialog.exec():
            self.status.setText("Import cancelled")
            return

        chosen = dialog.selected()

        if not chosen:
            self.status.setText("Nothing selected")
            return

        self.start_queue(chosen)

    def start_queue(self, chosen):
        Path(self.download_directory).mkdir(parents=True, exist_ok=True)

        self.queue = list(chosen)
        self.queue_total = len(chosen)
        self.queue_done = 0
        self.queue_failed = []

        self.next_in_queue()

    def next_in_queue(self):
        if not self.queue:
            self.end_queue()
            return

        name, url = self.queue.pop(0)
        number = self.queue_total - len(self.queue)

        self.current_name = name
        self.queue_prefix = f"[{number}/{self.queue_total}] "
        self.status.setText(f"{self.queue_prefix}Starting: {name}")

        job = YtDlpJob(
            download_arguments(url, self.download_directory, name), self
        )
        self.attach_job(
            job,
            self.queue_item_done,
            self.queue_item_failed,
            show_progress=True
        )

    def queue_item_done(self, lines):
        self.queue_done += 1
        self.after_job = self.next_in_queue

    def queue_item_failed(self, message):
        first_line = (message.splitlines() or ["Failed"])[0]
        self.queue_failed.append((self.current_name, first_line))
        self.after_job = self.next_in_queue  # keep going with the rest

    def end_queue(self):
        total, done, failed = self.queue_total, self.queue_done, self.queue_failed

        self.queue_total = 0
        self.queue_prefix = ""
        self.set_busy(False)
        self.progress.setVisible(False)
        self.refresh_library()

        summary = f"Downloaded {done} of {total} songs"

        if failed:
            summary += f" ({len(failed)} failed)"

        self.status.setText(summary)

        if failed:
            listing = "\n".join(
                f"{name}: {reason}" for name, reason in failed[:10]
            )

            if len(failed) > 10:
                listing += f"\n...and {len(failed) - 10} more"

            QtWidgets.QMessageBox.information(
                self,
                APP_NAME,
                f"{summary}.\n\n{listing}" + UPDATE_HINT
            )

    # ---- shutdown ----

    def closeEvent(self, event):
        self.player.stop()
        self.queue.clear()

        if self.job:
            self.job.cancel()
            self.job.wait(5000)

        event.accept()


if __name__ == "__main__":
    if os.name == "nt":
        # Lets Windows show Audiat's own icon on the taskbar, not Python's.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Audiat.Audiat"
            )
        except Exception:
            pass

    app = QtWidgets.QApplication(sys.argv)
    window = Audiat()
    window.show()
    sys.exit(app.exec())
