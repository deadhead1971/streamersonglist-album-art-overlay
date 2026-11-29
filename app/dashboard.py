"""
Flask dashboard: settings -> songlist sync -> bulk propose -> review -> review queue.

Local tool only — binds 127.0.0.1. The bulk-propose run is long (185+ throttled
iTunes calls) so it runs in a background thread with a polled progress endpoint;
request handlers never block on it.
"""

import io
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

import requests
from flask import (
    Flask, jsonify, redirect, render_template, request, send_file, url_for,
)
from PIL import Image

from . import (
    __version__, artwork, config, fileio, imaging, instance, library, runtime,
    songlist, sources, updates,
)
from .library import (
    Library, STATUS_PROPOSED, STATUS_UNVERIFIED,
    normalize_key,
)

log = logging.getLogger("artwork_fetcher")

app = Flask(__name__)


@app.context_processor
def inject_version():
    """
    Every page footer/banner can show which version is running, and whether
    this is the tray app (app/desktop.py sets request_quit) — its pages say
    "closing this tab doesn't stop your overlays" where a console run's say
    "keep the dashboard running".
    """
    return {"app_version": __version__,
            "desktop_app": request_quit is not None}


@app.errorhandler(library.ManifestUnreadable)
def manifest_unreadable(e):
    """
    Any request that needs the library while its manifest can't be read ends
    here, before it could save anything — which is the point. The banner on
    every dashboard page carries the same message.
    """
    if request.path.startswith("/api/") or request.path.endswith(".json"):
        return jsonify({"ok": False, "error": str(e)}), 503
    return app.response_class(str(e), status=503, mimetype="text/plain")


# Snapshot of the last fetched songlist (for the songs table). Lives beside the
# manifest so a removed-from-SSL song can still be shown/filtered.
SONGLIST_SNAPSHOT = config.LIBRARY_DIR / "songlist.json"

# iTunes rate limit is ~20/min; throttle the bulk run to ~3s/call.
PROPOSE_DELAY = 3.0

# Platforms the StreamerSonglist API accepts for username resolution.
_PLATFORMS = ("twitch", "youtube", "kick", "none")

# The token field is never pre-filled — not with the token, and not with a
# placeholder value standing in for it (see save_settings for why the old
# bullet mask had to go). `token_set` alone tells the page one is stored.


# ---------------------------------------------------------------------------
# Songlist sync
# ---------------------------------------------------------------------------

def merge_songlist(lib: Library, songs: list) -> list:
    """
    Ensure a manifest entry per fetched song and flag which songs are currently
    in the songlist (removed songs keep their entry with in_songlist=False).
    Returns the keys of the brand-new entries created, so the caller can send
    just those to the propose job.
    """
    # Several SSL songs can share one key: the key drops bracketed parts, so
    # "If I Could (duet with Alison)" and "If I Could (duet with Trey)" are one
    # library entry (one song, one cover). Group them so each entry is merged
    # once. Merging them one by one made the second spelling look like a rename
    # of the first, so every sync flipped the title and, unless the art was
    # confirmed, wiped the entry's search state.
    groups: dict = {}
    for song in songs:
        key = normalize_key(song.get("title", ""), song.get("artist", ""))
        groups.setdefault(key, []).append(song)
    present_keys = set(groups)
    for key, group in groups.items():
        if len(group) > 1:
            log.info("Sync: %d songlist songs share one library entry: %s",
                     len(group),
                     "; ".join(f"{s.get('title', '')} - {s.get('artist', '')}"
                               for s in group))

    added = []
    for key, entry in lib.all_entries().items():
        entry["in_songlist"] = key in present_keys

    for key, group in groups.items():
        current = lib.all_entries().get(key)
        # Keep the stored spelling if it is still one of the group's, so the
        # order SSL returns them in can't cause a rename; else the first.
        song = next(
            (s for s in group if current
             and s.get("title", "") == current.get("title")
             and s.get("artist", "") == current.get("artist")),
            group[0],
        )
        title = song.get("title", "")
        artist = song.get("artist", "")
        existed = current is not None
        entry = lib.ensure_entry(title, artist)
        entry["in_songlist"] = True
        entry["active"] = any(s.get("active", True) for s in group)
        if not existed:
            added.append(key)
        elif entry["title"] != title or entry["artist"] != artist:
            # Same normalised key but the SSL spelling changed (case, accents,
            # punctuation, bracketed parts). Adopt the new spelling — searches
            # are built from these fields — and, unless artwork is already
            # confirmed, reset the search state so a re-propose uses it.
            entry["title"] = title
            entry["artist"] = artist
            if entry.get("status") != "confirmed":
                entry["candidates"] = []
                entry["candidate_index"] = -1
                entry["candidates_tried"] = []
                entry["searched_sources"] = []
                if entry.get("status") in ("proposed", "rejected_all"):
                    entry["status"] = None
            lib.touch(entry)
        elif (
            entry.get("status") == "proposed"
            and not entry.get("candidates")
            and not lib.has_image(entry)
        ):
            # Stuck entry from an earlier sync that reset the candidate pool
            # without resetting the status: nothing to review, and bulk propose
            # skips non-empty statuses. Hand it back to the propose flow.
            entry["candidate_index"] = -1
            entry["candidates_tried"] = []
            entry["searched_sources"] = []
            entry["status"] = None
            lib.touch(entry)

    lib.save()
    SONGLIST_SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    SONGLIST_SNAPSHOT.write_text(
        json.dumps(songs, ensure_ascii=False), encoding="utf-8"
    )
    return added


# ---------------------------------------------------------------------------
# Bulk propose background job
# ---------------------------------------------------------------------------

class ProposeJob:
    def __init__(self):
        self.thread = None
        self.lock = threading.Lock()
        self.stop_flag = False
        self.running = False
        self.total = 0
        self.done = 0
        self.found = 0
        self.current = ""

    def status(self) -> dict:
        with self.lock:
            return {
                "running": self.running,
                "total": self.total,
                "done": self.done,
                "found": self.found,
                "current": self.current,
            }

    def start(self, cfg: dict, keys: list = None) -> bool:
        """
        Start a run. ``keys`` limits it to those manifest keys (a sync passes
        the songs it just added); None means every un-proposed song in the
        songlist, which is what the Find artwork button asks for.
        """
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.stop_flag = False
            self.done = 0
            self.found = 0
            self.current = ""
        self.thread = threading.Thread(target=self._run, args=(cfg, keys),
                                       daemon=True)
        self.thread.start()
        return True

    def stop(self):
        with self.lock:
            self.stop_flag = True

    def _run(self, cfg: dict, keys: list = None):
        # Fresh Library instance for the worker thread.
        try:
            lib = Library()
        except library.ManifestUnreadable:
            # Already logged, and bannered on every dashboard page. Proposing
            # into an unreadable manifest would start the library over.
            with self.lock:
                self.running = False
            return
        candidates = (
            lib.all_entries().items() if keys is None
            else [(k, lib.get_by_key(k)) for k in keys]
        )
        targets = [
            key for key, e in candidates
            if e and e.get("in_songlist") and not e.get("status")
        ]
        with self.lock:
            self.total = len(targets)

        try:
            for i, key in enumerate(targets):
                with self.lock:
                    if self.stop_flag:
                        break
                entry = lib.get_by_key(key)
                if entry is None:
                    continue
                with self.lock:
                    self.current = f"{entry['artist']} - {entry['title']}"
                try:
                    got = artwork.propose_entry(lib, cfg, entry)
                except Exception as e:  # never let one bad song kill the run
                    log.error("Propose failed for %s: %s", key, e)
                    got = False
                with self.lock:
                    self.done = i + 1
                    if got:
                        self.found += 1
                # Throttle iTunes — but not after the final item.
                if i < len(targets) - 1:
                    time.sleep(PROPOSE_DELAY)
        finally:
            with self.lock:
                self.running = False
                self.current = ""


propose_job = ProposeJob()


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------

# Thumbnail size for list views. The Songs table draws 66px squares; 256 is the
# smallest size the thumbnail cache keeps, and covers them at 2x and more.
LIST_THUMB_SIZE = 256


def _thumb_url(lib: Library, key: str, entry: dict):
    """
    URL of a small cached copy of the entry's image, or None if it has none.

    Versioned by the image file itself rather than by ``updated_at``: browsers
    keep this URL for good (see serve_image), so it must change whenever the
    picture does — including a file replaced by hand, which touches nothing in
    the manifest.
    """
    try:
        stat = lib.image_path(entry).stat()
    except (OSError, AttributeError):  # no file, or it just went away
        return None
    return url_for("serve_image", key=key, s=LIST_THUMB_SIZE,
                   v=f"{stat.st_mtime_ns:x}-{stat.st_size:x}")


def _send_thumbnail(thumb: Path):
    """
    A cached thumbnail, kept by the browser for good: its URL changes whenever
    the picture does (a content hash, or the file version from _thumb_url).

    Read through fileio.read_bytes rather than send_file's own open: on
    Windows, opening a file in the instant another request renames it into
    the cache fails with "Permission denied", and read_bytes rides that out.
    Thumbnails are small, so holding one in memory costs nothing.
    """
    resp = app.response_class(fileio.read_bytes(thumb), mimetype="image/webp")
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


def entry_view(lib: Library, key: str, entry: dict) -> dict:
    """JSON-friendly view of a manifest entry for the UI."""
    candidates = entry.get("candidates", [])
    idx = entry.get("candidate_index", -1)
    current = candidates[idx] if 0 <= idx < len(candidates) else None
    searched = entry.get("searched_sources", [])
    # The gallery shows every discovered candidate by its remote image URL, so
    # the user can pick any of them (not just cycle forward).
    candidate_views = [
        {
            "index": i,
            "url": c.get("url"),
            # What the gallery tile loads: an iTunes candidate is 1000px, and a
            # page of them is megabytes for tiles 150px wide.
            "preview": sources.itunes_art_url(c.get("url"),
                                              sources.ITUNES_PREVIEW_SIZE),
            "source": c.get("source"),
            "album": c.get("album"),
            "similarity": c.get("similarity"),
            "blocklisted": c.get("blocklisted", False),
        }
        for i, c in enumerate(candidates)
    ]
    return {
        "key": key,
        "title": entry.get("title"),
        "artist": entry.get("artist"),
        "status": entry.get("status"),
        "source": entry.get("source"),
        "album": entry.get("album"),
        "in_songlist": entry.get("in_songlist", False),
        "has_image": lib.has_image(entry),
        "updated_at": entry.get("updated_at"),
        "candidate_index": idx,
        "candidate_count": len(candidates),
        "candidate_album": current.get("album") if current else entry.get("album"),
        "candidate_source": current.get("source") if current else entry.get("source"),
        "similarity": current.get("similarity") if current else None,
        "candidates": candidate_views,
        "sources_exhausted": all(s in searched for s in artwork.SOURCE_ORDER),
        "image_url": url_for("serve_image", key=key,
                             v=entry.get("updated_at", "")) if lib.has_image(entry) else None,
        # For anything drawn small. The Songs table used to load image_url for
        # every row: 222 MB of full-size PNGs for a 186-song list.
        "thumb_url": _thumb_url(lib, key, entry),
    }


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    cfg = config.load_config()
    if not cfg.get("streamersonglist_username"):
        return redirect(url_for("settings_page"))
    return redirect(url_for("songs_page"))


@app.route("/settings")
def settings_page():
    cfg = config.load_config()
    # Fingerprint of the stored token — type plus its last four characters.
    # The field itself is never pre-filled, so without this there is nothing on
    # the page that distinguishes a working credential from one silently
    # replaced by something the browser filled in.
    stored_token = (cfg.get("api_token") or "").strip()
    return render_template("settings.html", cfg=cfg,
                           platforms=_PLATFORMS,
                           token_set=bool(stored_token),
                           token_hint=stored_token[-4:] if len(stored_token) >= 8 else "",
                           token_types=songlist.TOKEN_TYPES,
                           token_type=songlist.normalize_token_type(
                               cfg.get("api_token_type")),
                           update=updates.state(cfg),
                           can_quit=request_quit is not None,
                           your_files=[{"name": name, "label": label,
                                        "path": str(path)}
                                       for name, (label, path) in _FOLDERS.items()],
                           needs_setup=not cfg.get("streamersonglist_username"))


# Set by the desktop launcher (app/desktop.py) to stop the app from a request.
# None under `python -m app.dashboard`, whose console window is how it quits.
request_quit = None


# The folders /api/open-folder may open, by name. A fixed list, never a path
# from the request: the endpoint launches Explorer on whatever it is given.
_FOLDERS = {
    "data": ("Data folder", config.DATA_DIR),
    "library": ("Artwork library", config.LIBRARY_DIR),
    "log": ("Log file", config.LOG_FILE),
}


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    """
    Show one of _FOLDERS in Explorer (the data folder is hidden under AppData,
    so this is how a user finds it). JSON only, like /api/quit, so no other
    website can make it open windows. The log opens its folder with the file
    selected.
    """
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON only"}), 400
    entry = _FOLDERS.get(str((request.json or {}).get("name", "")))
    if entry is None:
        return jsonify({"ok": False, "error": "unknown folder"}), 400
    path = entry[1]
    try:
        if path == config.LOG_FILE:
            # Decided by name, never by is_file(): before the first log line
            # the file doesn't exist yet, and the folder branch's mkdir would
            # make a *directory* called artwork_fetcher.log, breaking logging.
            if path.is_file():
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                os.startfile(str(path.parent))  # noqa: S606 — a fixed folder
        else:
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))  # noqa: S606 — a fixed folder
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/api/quit", methods=["POST"])
def api_quit():
    """
    Quit the tray app — for when its icon is hidden or failed to start.
    JSON only: a cross-site page can't send a JSON POST without a CORS
    preflight, which this never answers, so no other website can stop it.
    """
    if not request.is_json or request_quit is None:
        return jsonify({"ok": False, "error": "not available"}), 400
    # After this response goes out, not before: shutdown stops the server.
    threading.Timer(0.3, request_quit).start()
    return jsonify({"ok": True})


def _verify_saved_credential(cfg: dict, previous_token: str) -> dict:
    """
    Check the token/type pair the user just submitted, before the save can be
    reported as a success. Returns query args for the settings redirect, and
    may correct ``api_token_type`` or put back the previous token.

    This exists because on 2026-08-31 a User token was saved carrying the
    Streamer prefix. SSL rejects that pair on every endpoint it has, so the
    runtime service was rejected 300ms after this handler redirected — while
    the page said "Settings saved." and both overlays quietly went empty for
    five hours. Every fact needed to catch it was available here, at save
    time, and nothing looked.

    Outcomes:
      * the pair works                → nothing to say
      * a different prefix works      → correct the type and say so
      * SSL rejects the token         → keep the credential that was already
        stored and report SSL's own reason. A value the user never typed (a
        password manager filling the box, which is what this form's
        username+password shape invites) must not be able to replace a
        working token.
      * SSL has no such channel       → save (the user typed that name), and
        say it is the username that is wrong, not the token
      * the check itself fails        → not a verdict: save, and say it could
        not be checked
    """
    token = (cfg.get("api_token") or "").strip()
    username = (cfg.get("streamersonglist_username") or "").strip()
    if not token or not username:
        return {}

    asked_for = songlist.normalize_token_type(cfg.get("api_token_type"))
    try:
        _, token_type = songlist.resolve_streamer_with_token_type(username, cfg=cfg)
    except (songlist.AuthRequired, songlist.Forbidden) as e:
        if previous_token and previous_token != token:
            cfg["api_token"] = previous_token
            return {"token_error": f"{e} The token you just entered was not "
                                   f"saved — the one that was already stored "
                                   f"is still in use."}
        return {"token_error": str(e)}
    except songlist.StreamerNotFound as e:
        # Before the generic branch, which would blame the token for this.
        return {"username_error": str(e)}
    except requests.RequestException as e:
        return {"token_warning": f"Saved, but the token could not be checked "
                                 f"just now: {e}"}

    if token_type != asked_for:
        cfg["api_token_type"] = token_type
        return {"token_fixed": token_type}
    return {}


@app.route("/settings", methods=["POST"])
def save_settings():
    cfg = config.load_config()
    form = request.form
    # Kept for _verify_saved_credential: a rejected new token must not be able
    # to displace a working one.
    previous_token = (cfg.get("api_token") or "").strip()

    cfg["streamersonglist_username"] = songlist.extract_username(
        form.get("streamersonglist_username", "").strip()
    )
    # API token: the field always renders empty, so a blank submit means "leave
    # it alone" rather than "clear it" — otherwise every settings save would
    # wipe the credential. Clearing is explicit.
    #
    # The field used to be pre-filled with a row of bullets and anything
    # starting with one was discarded as "that's just the mask". Pasting a new
    # token after the existing text — which is what clicking into a filled
    # password box and pasting does — therefore threw the token away and still
    # reported "Settings saved.". An empty box cannot be appended to.
    #
    # The leading-bullet strip is for pages served before this change: a tab
    # left open on the old settings form still submits the mask, and under the
    # new "anything non-blank is the token" rule that would overwrite a working
    # credential with bullets. All bullets means "keep"; bullets followed by
    # anything else is the old paste-after-the-mask case, and the real token is
    # what comes after. No SSL token starts with "•".
    token = form.get("api_token", "").strip().lstrip("•").strip()
    if form.get("api_token_clear") == "on":
        cfg["api_token"] = ""
    elif token:
        cfg["api_token"] = token
    cfg["api_token_type"] = songlist.normalize_token_type(form.get("api_token_type"))
    platform = form.get("platform", "twitch").strip().lower()
    cfg["platform"] = platform if platform in _PLATFORMS else "twitch"
    source = form.get("song_source", "streamersonglist").strip()
    cfg["song_source"] = source if source in ("streamersonglist", "file") else "streamersonglist"
    try:
        cfg["poll_interval"] = max(2, int(form.get("poll_interval", 10)))
    except (ValueError, TypeError):
        cfg["poll_interval"] = 10
    cfg["runtime_service"] = form.get("runtime_service") == "on"
    cfg["websocket_events"] = form.get("websocket_events") == "on"
    cfg["song_file"] = form.get("song_file", "").strip()
    cfg["output_image"] = form.get("output_image", "").strip()
    cfg["fallback_image"] = form.get("fallback_image", "").strip()
    cfg["itunes_country"] = form.get("itunes_country", "GB").strip() or "GB"
    cfg["lastfm_api_key"] = form.get("lastfm_api_key", "").strip()
    cfg["skip_artists"] = [
        a.strip() for a in form.get("skip_artists", "").split(",") if a.strip()
    ]
    try:
        cfg["image_size"] = int(form.get("image_size", 640))
    except ValueError:
        cfg["image_size"] = 640

    ref = cfg.setdefault("reflection", {})
    ref["enabled"] = form.get("reflection_enabled") == "on"
    for fld, cast in (("height", float), ("opacity", float), ("gap", int),
                      ("perspective", float), ("fade_power", float)):
        try:
            ref[fld] = cast(form.get(f"reflection_{fld}", ref.get(fld)))
        except (ValueError, TypeError):
            pass

    cfg.setdefault("updates", {})["check_enabled"] = (
        form.get("updates_check_enabled") == "on"
    )

    notice = _verify_saved_credential(cfg, previous_token)

    config.save_config(cfg)
    # Pick up the new username/source/interval without an app restart.
    if _runtime_wanted(cfg):
        runtime.service.restart(cfg)
    else:
        runtime.service.stop()
    return redirect(url_for("settings_page", saved=1, **notice))


@app.route("/songs")
def songs_page():
    cfg = config.load_config()
    if not cfg.get("streamersonglist_username"):
        return redirect(url_for("settings_page"))
    return render_template("songs.html", cfg=cfg)


@app.route("/review")
def review_page():
    if not config.load_config().get("streamersonglist_username"):
        return redirect(url_for("settings_page"))
    return render_template("review.html", mode="review",
                           title="Review proposed artwork")


@app.route("/queue")
def queue_page():
    if not config.load_config().get("streamersonglist_username"):
        return redirect(url_for("settings_page"))
    return render_template("review.html", mode="queue",
                           title="Review queue (live grabs)")


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

# Native file dialogs: the dashboard only ever runs on the streamer's own
# machine (Flask binds 127.0.0.1), so the server can pop a Windows file picker
# and hand the chosen path back to the page. Tkinter must own the main thread
# of its interpreter, which Flask request threads are not — so each dialog runs
# in a short-lived child process (app/filedialog.py). A lock stops double-clicks
# stacking dialogs.
_BROWSE_LOCK = threading.Lock()

_IMAGE_PATTERNS = ("*.png", "*.jpg", "*.jpeg")


def _pictures_dir():
    """The user's Pictures folder, where OneDrive may have moved it, or None."""
    home = Path.home()
    for candidate in (home / "Pictures", home / "OneDrive" / "Pictures"):
        if candidate.is_dir():
            return candidate
    return None


def _browse_start(kind: str, current: str, filetypes: str):
    """
    (initialdir, initialfile) for a dialog: the folder of whatever the field
    already holds, else the data folder for a file being saved (the output
    PNG), else Pictures for an image being opened. Anything else is left to
    the dialog's own default.
    """
    if current:
        path = Path(current)
        if path.parent.is_dir() and str(path.parent) not in ("", "."):
            return str(path.parent), path.name
    if kind == "save":
        return str(config.DATA_DIR), ""
    if any(p in filetypes.lower() for p in _IMAGE_PATTERNS):
        pictures = _pictures_dir()
        return (str(pictures) if pictures else ""), ""
    return "", ""


def _file_dialog_command(args):
    # sys.executable is Python in every mode (the installed app is the bundled
    # embeddable pythonw.exe). The cwd matters only from source; the installed
    # Python finds the app package through its ._pth file.
    return [sys.executable, "-m", "app.filedialog", *args], str(config.RESOURCE_DIR)


@app.route("/api/browse", methods=["POST"])
def api_browse():
    data = request.json or {}
    kind = "save" if data.get("kind") == "save" else "open"
    filetypes = str(data.get("filetypes", ""))
    initialdir, initialfile = _browse_start(
        kind, str(data.get("current", "")).strip(), filetypes)
    initialfile = initialfile or str(data.get("initialfile", ""))
    if not _BROWSE_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "error": "A file dialog is already open"}), 409
    handle, out_path = tempfile.mkstemp(prefix="albumart-browse-", suffix=".txt")
    os.close(handle)
    out = Path(out_path)
    out.unlink()  # the dialog creates it on answering; absent = it never did
    try:
        cmd, cwd = _file_dialog_command([
            "--kind", kind, "--initialfile", initialfile,
            "--initialdir", initialdir, "--filetypes", filetypes,
            "--out", str(out),
        ])
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=300)
        if result.returncode != 0 or not out.exists():
            log.error("File dialog failed (exit %s): %s", result.returncode,
                      result.stderr.decode("utf-8", "replace").strip()[-500:])
            return jsonify({"ok": False, "error": "File dialog failed"}), 500
        return jsonify({"ok": True,
                        "path": out.read_text(encoding="utf-8").strip()})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "File dialog timed out"}), 500
    finally:
        _BROWSE_LOCK.release()
        try:
            out.unlink()
        except OSError:
            pass


@app.route("/api/test-connection", methods=["POST"])
def api_test_connection():
    """
    Test the API credentials/username as currently typed into the settings
    form — the token doesn't have to be saved first, which is what makes this
    usable for "did I paste it right?".
    """
    body = request.json or {}
    cfg = config.load_config()
    # Field values from the unsaved form win; a blank token falls back to the
    # stored one (the form never renders the stored token, masked or otherwise).
    if body.get("token"):
        cfg["api_token"] = body["token"].strip()
    if body.get("platform"):
        cfg["platform"] = body["platform"].strip()
    if body.get("token_type"):
        cfg["api_token_type"] = songlist.normalize_token_type(body["token_type"])
    asked_for = songlist.normalize_token_type(cfg.get("api_token_type"))

    try:
        # Retries the other prefixes if this one is rejected, because nothing
        # about a token says which kind it is. The type that worked goes back
        # to the page so the select can correct itself before the user saves —
        # the test still only reports, it never writes config.json.
        streamer, token_type = songlist.resolve_streamer_with_token_type(
            body.get("username", ""), cfg=cfg)
        cfg["api_token_type"] = token_type
        sid = streamer.get("id")
        return jsonify({"ok": True, "id": sid,
                        "name": streamer.get("name"),
                        "avatar": streamer.get("avatar"),
                        "token_type": token_type,
                        "token_type_changed": token_type != asked_for,
                        "song_count": songlist.fetch_song_count(sid, cfg=cfg)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/sync", methods=["POST"])
def api_sync():
    cfg = config.load_config()
    username = cfg.get("streamersonglist_username")
    if not username:
        return jsonify({"ok": False, "error": "No username configured"}), 400
    try:
        streamer = songlist.resolve_streamer(username, cfg=cfg)
        songs = songlist.fetch_all_songs(streamer["id"], cfg=cfg)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    # An empty songlist is never a legitimate sync: merge_songlist clears
    # in_songlist on every entry before re-adding, so a 200 carrying zero songs
    # (wrong streamer, or an API shim answering for an unknown channel) would
    # silently flip the whole library out of the songlist.
    if not songs:
        return jsonify({
            "ok": False,
            "error": ("StreamerSonglist returned an empty songlist — refusing "
                      "to sync. Check the username in Settings and try again."),
        }), 400

    lib = Library()
    added = merge_songlist(lib, songs)
    # A newly added song is created empty and only the propose flow fills it in,
    # so without this it would sit invisible to the review queue until someone
    # thought to press Find artwork. Scoped to the new keys: a sync never
    # re-sweeps the whole library behind the user's back.
    proposing = bool(added) and propose_job.start(cfg, keys=added)
    entries = len({normalize_key(s.get("title", ""), s.get("artist", ""))
                   for s in songs})
    return jsonify({"ok": True, "total": len(songs), "added": len(added),
                    "merged": len(songs) - entries, "proposing": proposing})


@app.route("/api/entries")
def api_entries():
    """List entries for the songs table or a review filter."""
    lib = Library()
    flt = request.args.get("filter", "songlist")
    rows = []
    for key, entry in lib.all_entries().items():
        status = entry.get("status")
        if flt == "songlist" and not entry.get("in_songlist"):
            continue
        if flt == "review" and status not in (STATUS_PROPOSED, STATUS_UNVERIFIED):
            continue
        if (flt == "review" and status == STATUS_PROPOSED
                and entry.get("in_songlist") is False):
            # Proposed entries only exist via sync; in_songlist False means the
            # song was renamed/removed in SSL — don't resurface it for review.
            continue
        if flt == "queue" and status != STATUS_UNVERIFIED:
            continue
        rows.append(entry_view(lib, key, entry))
    # Stable, human-friendly order.
    rows.sort(key=lambda r: ((r["artist"] or "").lower(),
                             (r["title"] or "").lower()))
    return jsonify({"entries": rows})


@app.route("/api/entry")
def api_entry():
    lib = Library()
    key = request.args.get("key", "")
    entry = lib.get_by_key(key)
    if entry is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify(entry_view(lib, key, entry))


@app.route("/api/confirm", methods=["POST"])
def api_confirm():
    lib = Library()
    key = (request.json or {}).get("key", "")
    entry = lib.get_by_key(key)
    if entry is None or not lib.has_image(entry):
        return jsonify({"ok": False, "error": "no image to confirm"}), 400
    artwork.confirm_entry(lib, entry)
    return jsonify({"ok": True, **entry_view(lib, key, entry)})


@app.route("/api/select", methods=["POST"])
def api_select():
    """Pick a specific candidate from the gallery (by index) as the artwork."""
    lib = Library()
    body = request.json or {}
    key = body.get("key", "")
    entry = lib.get_by_key(key)
    if entry is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    try:
        index = int(body.get("index"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad index"}), 400
    try:
        artwork.select_candidate(lib, entry, index)
    except IndexError:
        return jsonify({"ok": False, "error": "index out of range"}), 400
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, **entry_view(lib, key, entry)})


@app.route("/api/more", methods=["POST"])
def api_more():
    """Pull the next source(s) of candidates into the gallery on demand."""
    lib = Library()
    cfg = config.load_config()
    key = (request.json or {}).get("key", "")
    entry = lib.get_by_key(key)
    if entry is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    added = artwork.find_more_candidates(lib, cfg, entry)
    return jsonify({"ok": True, "added": added, **entry_view(lib, key, entry)})


@app.route("/api/propose/one", methods=["POST"])
def api_propose_one():
    """
    Search + adopt artwork for one song that has never been through the propose
    flow. The review card calls this on arrival, so a song opened straight from
    the songs list (or one the sync's propose run hasn't reached yet) shows art
    instead of an empty card. A no-op for an entry that already has a status or
    an image, so it is safe to call on every card.
    """
    lib = Library()
    cfg = config.load_config()
    key = (request.json or {}).get("key", "")
    entry = lib.get_by_key(key)
    if entry is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    artwork.ensure_proposal(lib, cfg, entry)
    return jsonify({"ok": True, **entry_view(lib, key, entry)})


@app.route("/api/upload", methods=["POST"])
def api_upload():
    lib = Library()
    key = request.form.get("key", "")
    entry = lib.get_by_key(key)
    if entry is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"ok": False, "error": "no file"}), 400
    try:
        artwork.store_upload(lib, entry, file.read())
    except Exception as e:
        return jsonify({"ok": False, "error": f"bad image: {e}"}), 400
    return jsonify({"ok": True, **entry_view(lib, key, entry)})


@app.route("/api/propose/start", methods=["POST"])
def api_propose_start():
    cfg = config.load_config()
    started = propose_job.start(cfg)
    return jsonify({"ok": True, "started": started, **propose_job.status()})


@app.route("/api/propose/status")
def api_propose_status():
    return jsonify(propose_job.status())


@app.route("/api/propose/stop", methods=["POST"])
def api_propose_stop():
    propose_job.stop()
    return jsonify({"ok": True})


@app.route("/favicon.ico")
def favicon():
    """The app icon (packaging/icon.ico from source, bundled at the root)."""
    for path in (config.RESOURCE_DIR / "icon.ico",
                 config.RESOURCE_DIR / "packaging" / "icon.ico"):
        if path.is_file():
            return send_file(path, mimetype="image/x-icon", max_age=86400)
    return "", 404


@app.route("/img")
def serve_image():
    lib = Library()
    key = request.args.get("key", "")
    entry = lib.get_by_key(key)
    if entry is None:
        return "not found", 404
    path = lib.image_path(entry)
    if not path or not path.exists():
        return "no image", 404

    # ?s=<px>: a small WebP from the same content-hash cache as the art wall's
    # tiles, so a cover already thumbnailed for the wall is reused here.
    if request.args.get("s"):
        try:
            requested = int(request.args.get("s"))
        except (TypeError, ValueError):
            requested = LIST_THUMB_SIZE
        digest = library.content_hash(path)
        thumb = (imaging.ensure_thumbnail(path, digest,
                                          imaging.snap_thumb_size(max(1, requested)))
                 if digest else None)
        if thumb is not None:
            return _send_thumbnail(thumb)
        # An image that can't be thumbnailed still shows, just at full size.
    return send_file(path, mimetype="image/png")


# ---------------------------------------------------------------------------
# Update check
# ---------------------------------------------------------------------------

@app.route("/api/update")
def api_update():
    """Cached answer only — a page load must never wait on GitHub."""
    return jsonify(updates.state(config.load_config()))


@app.route("/api/update/check", methods=["POST"])
def api_update_check():
    """
    Force a fresh check ("Check now" on Settings). This is the one path that
    surfaces errors, because here the user asked for the answer.
    """
    updates.check()
    return jsonify(updates.state(config.load_config()))


@app.route("/api/update/skip", methods=["POST"])
def api_update_skip():
    """
    Dismiss the current release. Persisted, so it stays dismissed across
    restarts — but only for this version, so the next release still shows.
    Posting with no version clears the dismissal instead.
    """
    cfg = config.load_config()
    version = (request.json or {}).get("version", "") if request.is_json else ""
    cfg.setdefault("updates", {})["skipped_version"] = str(version).strip()
    config.save_config(cfg)
    return jsonify(updates.state(cfg))


# ---------------------------------------------------------------------------
# Runtime service + queue overlay
# ---------------------------------------------------------------------------

@app.route("/api/runtime/status")
def api_runtime_status():
    status = runtime.service.status()
    # Every dashboard page polls this, so the library's banner rides along.
    status["library"] = library.manifest_problem()
    return jsonify(status)


# Statuses whose stored image the overlay will show (rejected_all means the
# user turned everything down).
_OVERLAY_STATUSES = artwork.USABLE_STATUSES

_OVERLAY_PRESETS = ("dark", "light", "minimal", "glass")
_OVERLAY_ANIMATIONS = ("slide", "fade", "none")
_OVERLAY_SPEEDS = ("normal", "fast")
_OVERLAY_DIRECTIONS = ("column", "row")

# Card background opacity, in percent. Each preset has always drawn its card at
# its own alpha, and those stay the defaults: a saved ``card_opacity`` of None
# means "whatever the preset uses", so existing configs render unchanged and
# switching preset still lands on that preset's look. Minimal has no card, so
# it has no entry. Glass is capped because its text is white on a white tint —
# past ~40% the box washes the text out over anything but a dark scene.
CARD_OPACITY_DEFAULTS = {"dark": 82, "light": 88, "glass": 10}
CARD_OPACITY_MAX = {"glass": 40}


def _parse_card_opacity(value):
    """A form/query value -> 0..100, or None for "preset default"/unreadable."""
    if value is None or value == "" or value == "auto":
        return None
    try:
        return min(100, max(0, int(value)))
    except (TypeError, ValueError):
        return None


# Per-field text sizes, (config key, min, max) per overlay. ``font_size`` is the
# title; each of these is None until the user sets it, meaning "the field's
# usual proportion of the title" (the ratios live in the overlay CSS and in
# FIELD_SIZE_RATIOS). Storing a number by default would pin every field and
# stop them following a change to the title size.
QUEUE_FIELD_SIZES = (("position_size", 6, 72),
                     ("artist_size", 6, 72),
                     ("requester_size", 6, 72))
CURRENT_FIELD_SIZES = (("label_size", 6, 96),
                       ("artist_size", 6, 96),
                       ("requester_size", 6, 96))
# What a blank size resolves to, as a fraction of the title. Must match the
# em fallbacks in overlay.html / overlay_current.html.
FIELD_SIZE_RATIOS = {
    "overlay": {"position_size": 1.0, "artist_size": 0.85,
                "requester_size": 0.75},
    "overlay_current": {"label_size": 0.5, "artist_size": 0.78,
                        "requester_size": 0.6},
}


def _parse_field_size(value, lo: int, hi: int):
    """A form/query/config value -> clamped px, or None for "scale with title"."""
    if value is None or value == "" or value == "auto":
        return None
    try:
        return min(hi, max(lo, int(value)))
    except (TypeError, ValueError):
        return None


def effective_field_sizes(section: str, opts: dict) -> dict:
    """Every text field's px size as drawn, blanks resolved against the title."""
    title = opts.get("font_size") or config.DEFAULT_CONFIG[section]["font_size"]
    sizes = {"font_size": title}
    for key, ratio in FIELD_SIZE_RATIOS[section].items():
        val = opts.get(key)
        sizes[key] = val if val is not None else round(title * ratio)
    return sizes


def card_alpha(preset: str, card_opacity):
    """
    The alpha the overlay page draws its card at, or None for no card.

    Resolved here, not in the page, so the glass cap holds for a hand-edited
    config and a hand-typed ``?bg=`` alike.
    """
    if preset not in CARD_OPACITY_DEFAULTS:
        return None
    pct = _parse_card_opacity(card_opacity)
    if pct is None:
        pct = CARD_OPACITY_DEFAULTS[preset]
    pct = min(pct, CARD_OPACITY_MAX.get(preset, 100))
    return round(pct / 100, 2)

# The fields that make a row more than a cover. Whether any of them is on is
# what "artwork only" means, and two rules key off it (see overlay_options).
_OVERLAY_TEXT_KEYS = ("show_title", "show_artist", "show_requester")

# Query-param overrides so one config can drive multiple differently-styled
# browser sources: bools are 0/1, e.g. /overlay/queue?max=3&current=0&preset=glass
_OVERLAY_BOOL_KEYS = {
    "current": "include_current",
    "art": "show_artwork",
    "title": "show_title",
    "artist": "show_artist",
    "requester": "show_requester",
    "position": "show_position",
    "promo": "show_promo",
    "card": "show_card",
}


_CURRENT_LAYOUTS = ("horizontal", "vertical")

_CURRENT_BOOL_KEYS = {
    "art": "show_artwork",
    "title": "show_title",
    "artist": "show_artist",
    "requester": "show_requester",
    "label": "show_label",
    "hide_empty": "hide_when_empty",
    "promo": "show_promo",
}


def _merge_overlay_options(cfg: dict, args, section: str,
                           bool_keys: dict, int_specs, size_specs=()) -> dict:
    """Effective options for one overlay: defaults + config + query overrides."""
    opts = dict(config.DEFAULT_CONFIG[section])
    opts.update(cfg.get(section, {}))

    for param, key in bool_keys.items():
        if param in args:
            opts[key] = args.get(param) not in ("0", "false", "no", "")
    for param, key, lo, hi in int_specs:
        if param in args:
            try:
                opts[key] = min(hi, max(lo, int(args.get(param))))
            except (TypeError, ValueError):
                pass
    if args.get("preset") in _OVERLAY_PRESETS:
        opts["preset"] = args.get("preset")
    if args.get("anim") in _OVERLAY_ANIMATIONS:
        opts["animation"] = args.get("anim")
    if args.get("speed") in _OVERLAY_SPEEDS:
        opts["anim_speed"] = args.get("speed")
    if args.get("accent"):
        opts["accent"] = args.get("accent")
    # ?bg=0-100, or ?bg=auto for the preset's own value — the settings preview
    # needs "auto" to show a reset before it is saved.
    if "bg" in args:
        opts["card_opacity"] = _parse_card_opacity(args.get("bg"))
    else:
        opts["card_opacity"] = _parse_card_opacity(opts.get("card_opacity"))
    opts["card_alpha"] = card_alpha(opts["preset"], opts["card_opacity"])
    # Field sizes: a query param always wins, blank included — the settings
    # preview sends "" to show a size being cleared before it is saved.
    for key, lo, hi in size_specs:
        raw = args.get(key) if key in args else opts.get(key)
        opts[key] = _parse_field_size(raw, lo, hi)
    return opts


def overlay_options(cfg: dict, args) -> dict:
    """Effective queue overlay options: config defaults + query overrides."""
    opts = _merge_overlay_options(
        cfg, args, "overlay", _OVERLAY_BOOL_KEYS,
        (("max", "max_songs", 1, 20),
         ("font_size", "font_size", 8, 72),
         ("art_size", "art_size", 16, 300),
         ("art_radius", "art_radius", 0, 150),
         ("row_gap", "row_gap", 0, 100)),
        QUEUE_FIELD_SIZES)
    if args.get("dir") in _OVERLAY_DIRECTIONS:
        opts["direction"] = args.get("dir")
    if opts.get("direction") not in _OVERLAY_DIRECTIONS:
        opts["direction"] = "column"

    # Horizontal is artwork-only, and that is settled HERE rather than left to
    # the template or the settings form. The saved text choices are kept
    # untouched in config so switching back to a column restores them — but a
    # tab left open on the old form, or a hand-typed ?dir=row&title=1, must not
    # be able to render text the strip has no room for. Artwork is forced on
    # for the same reason: a row with every field off is an empty overlay.
    if opts["direction"] == "row":
        for key in _OVERLAY_TEXT_KEYS:
            opts[key] = False
        opts["show_artwork"] = True
    # With every text field off there is no meta block for the position number
    # to sit in, and beside a bare cover it puts the covers on an uneven pitch.
    if not any(opts[key] for key in _OVERLAY_TEXT_KEYS):
        opts["show_position"] = False
    return opts


def overlay_current_options(cfg: dict, args) -> dict:
    """Effective now-playing card options: config defaults + query overrides."""
    opts = _merge_overlay_options(
        cfg, args, "overlay_current", _CURRENT_BOOL_KEYS,
        (("font_size", "font_size", 8, 96),
         ("art_size", "art_size", 32, 600)),
        CURRENT_FIELD_SIZES)
    if args.get("layout") in _CURRENT_LAYOUTS:
        opts["layout"] = args.get("layout")
    if args.get("label_text"):
        opts["label_text"] = args.get("label_text")
    return opts


_WALL_FILTERS = ("songlist", "all")
_WALL_ORDERS = library.WALL_ORDERS
_WALL_AXES = ("row", "column")

_WALL_BOOL_KEYS = {
    "dedupe": "dedupe",
    "drift": "drift",
    "assemble": "assemble",
    "breathe": "breathe",
}

# (query param, config key, min, max). ``columns`` is capped at 12 because past
# that a normal library has over half of itself on screen at once, which leaves
# the swap nothing to draw on.
_WALL_INT_SPECS = (
    ("cols", "columns", 2, 12),
    ("gap", "gap", 0, 64),
    ("radius", "radius", 0, 64),
    ("swap", "swap_interval", 0, 3600),
    ("fade", "swap_fade", 0, 10000),
    ("hero", "hero_interval", 0, 3600),
)


def wall_options(cfg: dict, args) -> dict:
    """
    Effective art wall options: defaults + config + query overrides.

    Deliberately not routed through _merge_overlay_options: the wall has no
    preset, animation mode or accent colour, and that helper would graft those
    keys onto the section where nothing reads them.
    """
    opts = dict(config.DEFAULT_CONFIG["wall"])
    opts.update(cfg.get("wall", {}))

    for param, key in _WALL_BOOL_KEYS.items():
        if param in args:
            opts[key] = args.get(param) not in ("0", "false", "no", "")
    for param, key, lo, hi in _WALL_INT_SPECS:
        if param in args:
            try:
                opts[key] = min(hi, max(lo, int(args.get(param))))
            except (TypeError, ValueError):
                pass
    if args.get("filter") in _WALL_FILTERS:
        opts["filter"] = args.get("filter")
    if args.get("order") in _WALL_ORDERS:
        opts["order"] = args.get("order")
    if args.get("axis") in _WALL_AXES:
        opts["sort_axis"] = args.get("axis")
    # An unknown order from a hand-edited config would otherwise fall through
    # to "no sorting at all", which looks like the setting being ignored.
    if opts.get("order") not in _WALL_ORDERS:
        opts["order"] = "shuffle"
    if opts.get("sort_axis") not in _WALL_AXES:
        opts["sort_axis"] = "row"
    # ``source`` is reserved for a future live-queue mode. Coerce anything else
    # back rather than letting a stale config or a typo render an empty wall.
    if opts.get("source") != "library":
        opts["source"] = "library"
    return opts


def wall_pool(cfg: dict, opts: dict, lib=None) -> list:
    """The eligible tiles for these options, in no particular order."""
    return (lib or Library()).tile_pool(
        songlist_only=(opts.get("filter") == "songlist"),
        exclude=opts.get("exclude") or (),
        dedupe=bool(opts.get("dedupe", True)),
    )


def wall_tiles(cfg: dict, opts: dict) -> list:
    """The tile pool arranged into the configured order."""
    lib = Library()
    return library.order_tiles(lib, wall_pool(cfg, opts, lib),
                               opts.get("order", "shuffle"))


def _overlay_library():
    """
    The library for an overlay render, or None when its manifest can't be
    read. The overlay then shows the fallback image in place of each cover —
    never an error on stream, and never a failing poll every few seconds.
    """
    try:
        return Library()
    except library.ManifestUnreadable:
        return None


def _resolve_art(lib, title: str, artist: str) -> str:
    """URL of the stored artwork for a song, or the overlay fallback image."""
    entry = lib.get(title, artist) if lib is not None else None
    if (entry and entry.get("status") in _OVERLAY_STATUSES
            and lib.has_image(entry)):
        return url_for("serve_image", key=normalize_key(title, artist),
                       v=entry.get("updated_at", ""))
    return url_for("overlay_fallback_image")


# Avatar of the configured streamer, resolved at most once per username so the
# promo image cannot turn into an API call per overlay render.
_AVATAR_CACHE = {"key": None, "url": None}


def _streamer_avatar(cfg: dict):
    """
    The streamer's avatar URL, from the runtime service if it is up, else
    resolved and cached here.
    """
    url = runtime.service.status().get("avatar")
    if url:
        return url
    username = (cfg.get("streamersonglist_username") or "").strip()
    if not username:
        return None
    if _AVATAR_CACHE["key"] == username:
        return _AVATAR_CACHE["url"]
    try:
        streamer = songlist.resolve_streamer(username, cfg=cfg)
    except requests.RequestException:
        # Covers AuthRequired too, and none of it is fatal here — the promo
        # card just falls back to the fallback image.
        return None
    _AVATAR_CACHE.update(key=username, url=streamer.get("avatar"))
    return _AVATAR_CACHE["url"]


def _promo_image_path(cfg: dict, state: str) -> str:
    """
    The configured promo image for one card state. The closed card falls back
    to the open card's image, so a second graphic is optional.
    """
    promo = cfg.get("promo", {})
    path = (promo.get("closed_image") or "").strip() if state == "closed" else ""
    return path or (promo.get("image") or "").strip()


def _promo_version(cfg: dict, state: str = "open") -> str:
    """Cache-buster for the promo image, so swapping the file shows up in OBS."""
    path = _promo_image_path(cfg, state)
    if not path:
        return "avatar"
    try:
        return str(int(Path(path).stat().st_mtime))
    except OSError:
        return "0"


def _promo_item(cfg: dict, opts: dict, args):
    """
    The synthetic queue item for the empty-queue promo card, or None when the
    promo is off for this overlay, the queue has not been empty long enough, or
    requests are closed and no closed-card message is set.

    The fixed ``id`` is load-bearing: both overlays key their animations on it,
    so a promo that stays put across polls must keep one identity, and a real
    request landing must read as a different one — which is exactly what makes
    the swap animate like any other queue change. The two card states share it
    deliberately: open→closed restyles in place rather than animating out and
    back in.

    ``?promo_demo=1`` skips the empty-for delay; ``=open`` / ``=closed`` also
    pin the card state, for styling both without touching StreamerSonglist.
    """
    if not opts.get("show_promo"):
        return None
    promo = cfg.get("promo", {})

    demo = (args.get("promo_demo") or "").strip().lower()
    if demo in ("0", "false", "no"):
        demo = ""
    if not demo:
        try:
            delay = min(300, max(0, int(promo.get("delay_seconds", 8))))
        except (TypeError, ValueError):
            delay = 8
        # None means "not empty", or "no poll has landed yet" — and not having
        # looked is not the same as there being nothing there.
        empty_for = runtime.service.empty_for()
        if empty_for is None or empty_for < delay:
            return None

    # Only a definite "closed" picks the closed card. Unknown — no username, or
    # a check that has never succeeded — reads as open: losing the card on a
    # failed API read is worse than showing it a minute after requests shut.
    if demo in ("open", "closed"):
        active = demo == "open"
    else:
        active = runtime.service.requests_active() is not False

    state = "open" if active else "closed"
    text = (promo.get("text" if active else "closed_text") or "").strip()
    subtext = (promo.get("subtext" if active else "closed_subtext") or "").strip()
    # A blank closed message is how you say "show nothing while requests are
    # shut" — there is no separate checkbox for it.
    if not active and not text:
        return None

    return {
        "id": "promo",
        "promo": True,
        "position": None,
        "title": text,
        "artist": subtext,
        "requester": None,
        "art": url_for("overlay_promo_image", state=state,
                       v=_promo_version(cfg, state)),
    }


@app.route("/overlay/promo.png")
def overlay_promo_image():
    """
    Art for the promo card: the configured image, else the streamer's avatar,
    else whatever the fallback image would be.

    This is a route rather than a path handed to the page because the overlays
    are served over http, and a browser source will not load a file:// image
    from an http page.
    """
    cfg = config.load_config()
    path = _promo_image_path(cfg, request.args.get("state", "open"))
    if path and Path(path).exists():
        return send_file(path)
    avatar = _streamer_avatar(cfg)
    if avatar:
        # Redirect rather than proxy: the avatar URL is public and OBS follows
        # it, so there is nothing to gain from streaming the bytes twice.
        return redirect(avatar)
    return overlay_fallback_image()


@app.route("/overlay/queue.json")
def overlay_queue_json():
    cfg = config.load_config()
    opts = overlay_options(cfg, request.args)

    # `upcoming` excludes the now-playing song, so the now-playing card is
    # prepended rather than the list being sliced.
    playing, upcoming = runtime.service.get_queue(cfg)
    items = list(upcoming)
    if opts["include_current"] and playing is not None:
        items.insert(0, playing)
    items = items[: opts["max_songs"]]

    lib = _overlay_library()
    rows = []
    # Display numbering, not the API's: v2 numbers the now-playing song 0 and
    # restarts the upcoming queue at 1. Excluding the current song still starts
    # the list at 2, exactly as it reads today.
    for pos, item in enumerate(items, start=1 if opts["include_current"] else 2):
        view = songlist.queue_item_view(item, pos)
        if view is None:
            continue
        view["art"] = _resolve_art(lib, view["title"], view["artist"])
        rows.append(view)

    # Nothing to show: offer the promo card instead of an empty overlay. Note
    # this is "this overlay has no rows", so with the current song excluded a
    # last song playing out with nothing behind it counts as empty here — the
    # now-playing card beside it still shows the real song.
    if not rows:
        promo = _promo_item(cfg, opts, request.args)
        if promo is not None:
            rows.append(promo)

    # The overlay page ignores this (an OBS source must never render an error
    # on stream) — it is here so opening the URL says why the list is empty.
    error, _kind = runtime.service.error()
    return jsonify({"items": rows, "options": opts, "error": error})


@app.route("/overlay/fallback.png")
def overlay_fallback_image():
    """The configured fallback image, or a plain dark placeholder square."""
    cfg = config.load_config()
    fallback = cfg.get("fallback_image")
    if fallback and Path(fallback).exists():
        return send_file(fallback)
    buf = io.BytesIO()
    Image.new("RGBA", (300, 300), (30, 30, 30, 255)).save(buf, "PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")


@app.route("/overlay/queue")
def overlay_queue_page():
    cfg = config.load_config()
    opts = overlay_options(cfg, request.args)
    return render_template("overlay.html", opts=opts,
                           qs=request.query_string.decode("utf-8"))


@app.route("/overlay/current.json")
def overlay_current_json():
    cfg = config.load_config()
    opts = overlay_current_options(cfg, request.args)
    playing, upcoming = runtime.service.get_queue(cfg)
    # The now-playing slot, falling back to the head of the upcoming queue when
    # nothing has been promoted into it.
    item = playing if playing is not None else (upcoming[0] if upcoming else None)
    view = songlist.queue_item_view(item, 1) if item is not None else None
    if view is not None:
        view["art"] = _resolve_art(_overlay_library(), view["title"],
                                   view["artist"])
    else:
        # Promo card wins over hide_when_empty: showing something is the point.
        view = _promo_item(cfg, opts, request.args)
    error, _kind = runtime.service.error()
    return jsonify({"item": view, "options": opts, "error": error})


@app.route("/overlay/current")
def overlay_current_page():
    cfg = config.load_config()
    opts = overlay_current_options(cfg, request.args)
    return render_template("overlay_current.html", opts=opts,
                           qs=request.query_string.decode("utf-8"))


# ---------------------------------------------------------------------------
# Art wall
# ---------------------------------------------------------------------------

@app.route("/overlay/wall")
def overlay_wall_page():
    cfg = config.load_config()
    opts = wall_options(cfg, request.args)
    return render_template("overlay_wall.html", opts=opts,
                           pick=request.args.get("pick") == "1",
                           qs=request.query_string.decode("utf-8"))


@app.route("/overlay/wall.json")
def overlay_wall_json():
    """
    The tile pool, fetched once on page load and never polled — the wall reads
    library data, not the queue, so there is nothing to poll for. That makes it
    the cheapest overlay on the server and the most expensive in the browser,
    the exact inverse of the queue and now-playing cards.
    """
    cfg = config.load_config()
    opts = wall_options(cfg, request.args)
    return jsonify({"tiles": wall_tiles(cfg, opts), "options": opts})


@app.route("/overlay/wall/tile")
def overlay_wall_tile():
    """
    One thumbnail, addressed by image content hash rather than by library key,
    so identical artwork shares a single URL and therefore a single browser
    cache entry. Cached immutably: the hash IS the version, so changed artwork
    is a different URL and a stale image cannot be served.
    """
    digest = (request.args.get("h") or "").strip().lower()
    if len(digest) != 32 or not all(c in "0123456789abcdef" for c in digest):
        return "bad hash", 400
    try:
        requested = int(request.args.get("s", 512))
    except (TypeError, ValueError):
        requested = 512
    size = imaging.snap_thumb_size(max(1, requested))

    thumb = imaging.thumbnail_path(digest, size)
    if not thumb.exists():
        source = Library().path_for_hash(digest)
        if source is None:
            return "not found", 404
        thumb = imaging.ensure_thumbnail(source, digest, size)
        if thumb is None:
            return "unreadable", 404

    return _send_thumbnail(thumb)


@app.route("/overlay/wall/exclude", methods=["POST"])
def overlay_wall_exclude():
    """
    Hide or restore one cover. Clicking a tile in the settings preview is the
    whole curation story — an exclude list rather than a picker, because the
    real case is "that one cover is wrong", not "let me choose all 128".
    """
    data = request.json or {}
    action = data.get("action")
    cfg = config.load_config()
    opts = cfg.setdefault("wall", {})

    if action == "show_all":
        opts["exclude"] = []
        config.save_config(cfg)
        return jsonify({"ok": True, "excluded": 0})

    digest = str(data.get("hash", "")).strip().lower()
    if len(digest) != 32 or not all(c in "0123456789abcdef" for c in digest):
        return jsonify({"ok": False, "error": "bad hash"}), 400

    excluded = [h for h in (opts.get("exclude") or []) if h != digest]
    if action != "show":
        excluded.append(digest)
    opts["exclude"] = excluded
    config.save_config(cfg)
    return jsonify({"ok": True, "excluded": len(excluded)})


@app.route("/overlay")
def overlay_settings_page():
    cfg = config.load_config()
    if not cfg.get("streamersonglist_username"):
        return redirect(url_for("settings_page"))
    opts = overlay_options(cfg, {})
    cur_opts = overlay_current_options(cfg, {})
    overlay_url = url_for("overlay_queue_page", _external=True)
    current_url = url_for("overlay_current_page", _external=True)
    loader_dir = config.OBS_DIR

    # The wall's tile count drives the headroom advice in its panel. Hashing the
    # library the first time costs a second or so; it is memoised per file after
    # that, and this is a page load, never a request the overlays wait on.
    wall_opts = wall_options(cfg, {})
    # Only the count is needed here, so skip the ordering pass — colour sorts
    # profile every cover, which is wasted work for a number.
    wall_count = len(wall_pool(cfg, wall_opts))

    # Hidden covers are shown back as thumbnails so they can be restored one at
    # a time. They are excluded from the pool by definition, so look them up
    # against the unfiltered library rather than the pool.
    wall_hidden = []
    excluded = wall_opts.get("exclude") or []
    if excluded:
        everything = {
            tile["hash"]: tile
            for tile in Library().tile_pool(songlist_only=False, dedupe=False)
        }
        for digest in excluded:
            found = everything.get(digest)
            wall_hidden.append({
                "hash": digest,
                "name": found["songs"][0] if found else "No longer in your library",
                "known": found is not None,
            })

    return render_template("overlay_settings.html", opts=opts, cfg=cfg,
                           queue_loader=str(loader_dir / "overlay_queue.html"),
                           current_loader=str(loader_dir / "overlay_current.html"),
                           cur_opts=cur_opts, current_url=current_url,
                           cur_sizes=effective_field_sizes("overlay_current",
                                                           cur_opts),
                           field_ratios=FIELD_SIZE_RATIOS,
                           promo=cfg.get("promo", {}),
                           has_avatar=bool(_streamer_avatar(cfg)),
                           layouts=_CURRENT_LAYOUTS,
                           wall_opts=wall_opts, wall_pool=wall_count,
                           wall_hidden=wall_hidden,
                           wall_url=url_for("overlay_wall_page", _external=True),
                           wall_loader=str(loader_dir / "overlay_wall.html"),
                           wall_filters=_WALL_FILTERS, wall_orders=_WALL_ORDERS,
                           wall_axes=_WALL_AXES,
                           overlay_url=overlay_url, presets=_OVERLAY_PRESETS,
                           opacity_defaults=CARD_OPACITY_DEFAULTS,
                           opacity_max=CARD_OPACITY_MAX,
                           animations=_OVERLAY_ANIMATIONS, speeds=_OVERLAY_SPEEDS)


@app.route("/overlay", methods=["POST"])
def save_overlay_settings():
    cfg = config.load_config()
    form = request.form
    opts = cfg.setdefault("overlay", {})

    for key in _OVERLAY_BOOL_KEYS.values():
        opts[key] = form.get(key) == "on"
    try:
        opts["max_songs"] = min(20, max(1, int(form.get("max_songs", 5))))
    except (TypeError, ValueError):
        opts["max_songs"] = 5
    for key, default, lo, hi in (("font_size", 20, 8, 72),
                                 ("art_size", 56, 16, 300),
                                 ("art_radius", 6, 0, 150),
                                 ("row_gap", 10, 0, 100)):
        try:
            opts[key] = min(hi, max(lo, int(form.get(key, default))))
        except (TypeError, ValueError):
            opts[key] = default
    direction = form.get("direction", "column")
    opts["direction"] = (direction if direction in _OVERLAY_DIRECTIONS
                         else "column")
    preset = form.get("preset", "dark")
    opts["preset"] = preset if preset in _OVERLAY_PRESETS else "dark"
    opts["card_opacity"] = _parse_card_opacity(form.get("card_opacity"))
    for key, lo, hi in QUEUE_FIELD_SIZES:
        opts[key] = _parse_field_size(form.get(key), lo, hi)
    animation = form.get("animation", "slide")
    opts["animation"] = animation if animation in _OVERLAY_ANIMATIONS else "slide"
    speed = form.get("anim_speed", "normal")
    opts["anim_speed"] = speed if speed in _OVERLAY_SPEEDS else "normal"
    opts["accent"] = form.get("accent", "#4da3ff").strip() or "#4da3ff"

    config.save_config(cfg)
    return redirect(url_for("overlay_settings_page", saved=1) + "#queue-overlay")


@app.route("/overlay/current", methods=["POST"])
def save_overlay_current_settings():
    cfg = config.load_config()
    form = request.form
    opts = cfg.setdefault("overlay_current", {})

    for key in _CURRENT_BOOL_KEYS.values():
        opts[key] = form.get(key) == "on"
    for key, default, lo, hi in (("font_size", 26, 8, 96),
                                 ("art_size", 160, 32, 600)):
        try:
            opts[key] = min(hi, max(lo, int(form.get(key, default))))
        except (TypeError, ValueError):
            opts[key] = default
    layout = form.get("layout", "horizontal")
    opts["layout"] = layout if layout in _CURRENT_LAYOUTS else "horizontal"
    preset = form.get("preset", "dark")
    opts["preset"] = preset if preset in _OVERLAY_PRESETS else "dark"
    opts["card_opacity"] = _parse_card_opacity(form.get("card_opacity"))
    for key, lo, hi in CURRENT_FIELD_SIZES:
        opts[key] = _parse_field_size(form.get(key), lo, hi)
    animation = form.get("animation", "fade")
    opts["animation"] = animation if animation in _OVERLAY_ANIMATIONS else "fade"
    speed = form.get("anim_speed", "normal")
    opts["anim_speed"] = speed if speed in _OVERLAY_SPEEDS else "normal"
    opts["accent"] = form.get("accent", "#4da3ff").strip() or "#4da3ff"
    opts["label_text"] = form.get("label_text", "").strip() or "Now playing"

    config.save_config(cfg)
    return redirect(url_for("overlay_settings_page", saved="current")
                    + "#current-overlay")


@app.route("/overlay/promo", methods=["POST"])
def save_overlay_promo_settings():
    """
    The promo card's content. Shared by both overlays — only whether each one
    shows it (``show_promo``) is per-overlay, saved with that overlay's form.
    """
    cfg = config.load_config()
    form = request.form
    opts = cfg.setdefault("promo", {})

    for key in ("text", "subtext", "image",
                "closed_text", "closed_subtext", "closed_image"):
        opts[key] = form.get(key, "").strip()
    try:
        opts["delay_seconds"] = min(300, max(0, int(form.get("delay_seconds", 8))))
    except (TypeError, ValueError):
        opts["delay_seconds"] = 8

    config.save_config(cfg)
    return redirect(url_for("overlay_settings_page", saved="promo") + "#promo")


@app.route("/overlay/wall", methods=["POST"])
def save_overlay_wall_settings():
    cfg = config.load_config()
    form = request.form
    opts = cfg.setdefault("wall", {})
    defaults = config.DEFAULT_CONFIG["wall"]

    for key in _WALL_BOOL_KEYS.values():
        opts[key] = form.get(key) == "on"
    for _param, key, lo, hi in _WALL_INT_SPECS:
        try:
            opts[key] = min(hi, max(lo, int(form.get(key, defaults[key]))))
        except (TypeError, ValueError):
            opts[key] = defaults[key]
    filt = form.get("filter", "songlist")
    opts["filter"] = filt if filt in _WALL_FILTERS else "songlist"
    order = form.get("order", "shuffle")
    opts["order"] = order if order in _WALL_ORDERS else "shuffle"
    axis = form.get("sort_axis", "row")
    opts["sort_axis"] = axis if axis in _WALL_AXES else "row"
    # ``exclude`` is deliberately absent from this form: hiding and restoring
    # happen immediately via /overlay/wall/exclude, so saving these settings
    # must leave the list exactly as it found it.

    config.save_config(cfg)
    return redirect(url_for("overlay_settings_page", saved="wall") + "#wall")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _runtime_wanted(cfg: dict) -> bool:
    """
    Whether the runtime service should run: enabled, and there's a song source
    to drive it (a username for queue mode; file mode works without one — the
    overlay just stays empty).
    """
    if not cfg.get("runtime_service", True):
        return False
    return bool(cfg.get("streamersonglist_username")) or \
        cfg.get("song_source", "streamersonglist") == "file"


def _port_owner(host: str, port: int):
    """
    What is already listening on ``host:port``: ``"dashboard"`` (another
    instance of this app), ``"other"`` (some other server), or None (free).

    Connecting is the only check that works here. A bind test is not enough on
    Windows: Werkzeug sets SO_REUSEADDR, so a second dashboard binds an
    already-bound port *successfully* and the two instances then share it — the
    older one keeps answering with whatever code it started with while the new
    one looks perfectly healthy, and since the log path comes from ``__file__``
    they both write the same log. That cost a real debugging session on
    2026-08-17, with a stale instance serving a fixed overlay's old output.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        if probe.connect_ex((host, port)) != 0:
            return None
    try:
        # Ours answers this with JSON; anything else identifies as "other".
        resp = requests.get(f"http://{host}:{port}/api/runtime/status", timeout=2)
        if resp.ok and "running" in resp.json():
            return "dashboard"
    except (requests.RequestException, ValueError):
        pass
    return "other"


def wait_for_dashboard(host: str, port: int, timeout: float = 10.0):
    """
    For a launch that found another copy holding the instance lock: that copy
    may still be starting, so give it a few seconds to answer before saying
    anything. Returns _port_owner's verdict, None if nothing answered in time.
    """
    deadline = time.monotonic() + timeout
    while True:
        owner = _port_owner(host, port)
        if owner is not None or time.monotonic() >= deadline:
            return owner
        time.sleep(0.25)


def sync_obs_loaders():
    """
    Copy the bundled OBS loaders into the data folder, for an installed copy.

    OBS stores a local-file browser source as an absolute path, so the loaders
    must live somewhere that survives an upgrade, a reinstall to another
    folder, and uninstalling — the data folder, not the program folder.
    Rewritten only when the bytes differ, so a new version's loader fixes
    arrive without touching the file on every launch. From source they are
    served straight from the repo's obs/ and this does nothing.
    """
    if not config.SEPARATE_DATA_DIR:
        return
    try:
        config.OBS_DIR.mkdir(parents=True, exist_ok=True)
        for src in sorted(config.BUNDLED_OBS_DIR.glob("*.html")):
            data = src.read_bytes()
            dest = config.OBS_DIR / src.name
            try:
                if dest.read_bytes() == data:
                    continue
            except OSError:
                pass
            fileio.write_atomic(dest, data)
            log.info("Updated OBS loader %s", dest)
    except OSError as e:
        # Not fatal: any loader already there still works, since they only
        # point at 127.0.0.1:5050.
        log.error("Could not update the OBS loaders in %s: %s", config.OBS_DIR, e)


def prepare() -> bool:
    """
    Everything a launch does before serving: logging, config, loaders, the
    manifest check, the update check and the runtime service. Shared by run()
    and the desktop launcher (app/desktop.py). The caller must already hold
    the instance lock and have checked the port — a second runtime service
    would poll SSL and fight the first one for the output PNG.

    Returns True on the first run (a fresh config.json was just created).
    """
    artwork.setup_logging()
    first_run = config.ensure_config()
    if first_run:
        log.info("First run: created %s", config.CONFIG_PATH)
    sync_obs_loaders()
    # Load the manifest before anything can write to it, so a damaged one is
    # restored from its backup (or reported) now rather than mid-stream.
    try:
        Library()
    except library.ManifestUnreadable:
        pass  # logged by the library, and bannered on every dashboard page
    cfg = config.load_config()
    updates.start_background_check(cfg)
    if _runtime_wanted(cfg):
        runtime.service.start(cfg)
    return first_run


def run(host="127.0.0.1", port=5050, open_browser=True):
    artwork.setup_logging()

    # The lock first: the port check alone lets two launches a second apart
    # both see a free port (see app/instance.py).
    if instance.acquire():
        owner = _port_owner(host, port)
    else:
        owner = wait_for_dashboard(host, port) or "starting"
    if owner is not None:
        url = f"http://{host}:{port}/"
        if owner == "dashboard":
            message = (f"The dashboard is already running at {url}\n"
                       f"Open that, or close the other window first if you "
                       f"meant to restart it.")
        elif owner == "starting":
            message = ("Another copy of the dashboard is running but isn't "
                       f"answering at {url} yet. Wait a moment and open that, "
                       "or close the other copy first.")
        else:
            message = (f"Port {port} is already in use by another program, so "
                       f"the dashboard can't start.")
        if owner != "starting":
            message += (f"\nTo find what is holding the port:  "
                        f"netstat -ano | findstr :{port}")
        log.error("Refusing to start: %s", message.replace("\n", " "))
        print(f"\n{message}\n")
        raise SystemExit(1)

    first_run = prepare()
    if open_browser:
        target = "settings" if first_run else ""
        threading.Timer(
            1.0, lambda: webbrowser.open(f"http://{host}:{port}/{target}")
        ).start()
    app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    run()
