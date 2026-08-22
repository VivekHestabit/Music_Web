"""
Personal Jukebox — web UI around the existing yt-dlp + ffmpeg setup.

Replaces the SSH + Termius + VLC workflow with a single browser page:
type a song name, audio downloads via yt-dlp into ~/stream/now.m4a and
plays inline; the background video is fetched afterwards.

Run directly for testing:
    python3 app.py
Or install as a systemd service — see SETUP.md.
"""

import json
import logging
import os
import random
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder="static", static_url_path="")

# Keep app.log / cloudflared.log small: the media-streaming endpoints fire
# hundreds of range requests per song, which otherwise bloat the logs fast.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

LOG_MAX_BYTES = 512 * 1024   # rotate once the file grows past this
LOG_KEEP_BYTES = 128 * 1024  # newest tail kept after a trim


def _trim_log(path: str):
    """Keep only the last LOG_KEEP_BYTES of an append-mode log file.
    Rewrites the same inode so writers (O_APPEND fds) keep appending."""
    try:
        if os.path.getsize(path) <= LOG_MAX_BYTES:
            return
        with open(path, "rb") as f:
            f.seek(-LOG_KEEP_BYTES, os.SEEK_END)
            tail = f.read()
        marker = f"\n--- log trimmed {datetime.now(timezone.utc).isoformat(timespec='seconds')} ---\n".encode()
        with open(path, "r+b") as f:
            f.write(marker + tail)
            f.truncate()
    except OSError:
        pass


def _log_rotator():
    while True:
        time.sleep(600)
        for name in ("app.log", "cloudflared.log"):
            _trim_log(os.path.join(BASE_DIR, name))

STREAM_DIR = os.path.expanduser("~/stream")
NOW_AUDIO = os.path.join(STREAM_DIR, "now.m4a")
NOW_ART = os.path.join(STREAM_DIR, "now.jpg")
NOW_VIDEO = os.path.join(STREAM_DIR, "now.mp4")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")
LIKED_FILE = os.path.join(BASE_DIR, "liked.json")

YTDLP = (
    os.environ.get("YTDLP_PATH")
    or shutil.which("yt-dlp")
    or os.path.join(BASE_DIR, "venv", "bin", "yt-dlp")
)
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")


def _extra_args():
    """Args every yt-dlp call needs: login cookies (bot-check bypass) and
    the EJS challenge solver (YouTube signature/n-challenge)."""
    args = []
    if os.path.exists(COOKIES_FILE):
        args += ["--cookies", COOKIES_FILE]
    args += ["--remote-components", "ejs:github"]
    return args

HISTORY_MAX = 6

TITLE_CLEAN_RE = re.compile(
    r"\s*[\(\[（【][^)\]）】]*(?:official|video|audio|lyrics?|remaster(?:ed)?|\b4k\b|\bhd\b|music\s+video)[^)\]）】]*[\)\]）】]",
    re.IGNORECASE,
)


def _clean_title(raw: str) -> str:
    title = TITLE_CLEAN_RE.sub("", raw)
    title = re.sub(r"\s{2,}", " ", title).strip().strip(" -|—")
    return title or raw

STATE_LOCK = threading.Lock()
STATE = {"status": "idle", "query": None, "title": None, "error": None}


def _set_state(**kwargs):
    with STATE_LOCK:
        STATE.update(kwargs)


def _record_play(query: str, title: str, video_id: str | None = None):
    entry = {
        "query": query,
        "title": title,
        "played_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if video_id:
        entry["video_id"] = video_id
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            plays = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        plays = []
    plays.append(entry)
    plays = plays[-HISTORY_MAX:]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(plays, f, indent=2)


def _download_song(query: str, video_id: str | None = None):
    _set_state(status="downloading", query=query, error=None, title=None)
    try:
        os.makedirs(STREAM_DIR, exist_ok=True)
        for f in (NOW_AUDIO, NOW_ART, NOW_VIDEO):
            if os.path.exists(f):
                os.remove(f)
        for f in os.listdir(STREAM_DIR):
            if f.startswith("now_audio."):
                os.remove(os.path.join(STREAM_DIR, f))

        source = (
            f"https://www.youtube.com/watch?v={video_id}"
            if video_id else f"ytsearch1:{query}"
        )
        common = [
            source,
            "--print", "id",
            "--print", "title",
            "--no-simulate",
            "--no-playlist",
            "--write-thumbnail",
            "--convert-thumbnails", "jpg",
            "-v",
        ] + _extra_args()

        def _fetch_video():
            """Runs in parallel with the audio download so the background
            video is ready at roughly the same time as the song."""
            video_cmd = [
                YTDLP,
                "-f", "bestvideo[height<=360]+bestaudio/best[height<=360]",
                "--merge-output-format", "mp4",
                "--force-overwrites",
                "-o", os.path.join(STREAM_DIR, "now.%(ext)s"),
            ] + common
            try:
                out = subprocess.run(video_cmd, capture_output=True, text=True, timeout=300)
                print(f"[dial] background video returncode: {out.returncode}", flush=True)
            except Exception as e:
                print(f"[dial] background video failed: {e}", flush=True)

        threading.Thread(target=_fetch_video, daemon=True).start()

        audio_cmd = [
            YTDLP,
            "-f", "bestaudio[ext=m4a]/bestaudio",
            "-o", os.path.join(STREAM_DIR, "now_audio.%(ext)s"),
        ] + common

        result = None
        for attempt in range(1, 3):
            if attempt > 1:
                time.sleep(2)
            print(f"[dial] attempt {attempt}: {' '.join(audio_cmd)}", flush=True)
            result = subprocess.run(audio_cmd, capture_output=True, text=True, timeout=180)
            print(f"[dial] returncode: {result.returncode}", flush=True)

            if result.returncode == 0 and os.path.exists(NOW_AUDIO):
                break
            print(f"[dial] attempt {attempt} failed, retrying...", flush=True)

        audio_tmp = os.path.join(STREAM_DIR, "now_audio.m4a")
        if not os.path.exists(audio_tmp):
            audio_tmp = next(
                (
                    os.path.join(STREAM_DIR, f)
                    for f in os.listdir(STREAM_DIR)
                    if f.startswith("now_audio.") and not f.endswith(".jpg")
                ),
                None,
            )
        if result.returncode != 0 or not audio_tmp:
            err = (result.stderr or "").strip().splitlines()
            raise RuntimeError(err[-1] if err else "yt-dlp failed with no error output after 2 attempts")

        os.replace(audio_tmp, NOW_AUDIO)
        art_tmp = os.path.join(STREAM_DIR, "now_audio.jpg")
        if os.path.exists(art_tmp):
            os.replace(art_tmp, NOW_ART)

        title_lines = [l for l in (result.stdout or "").strip().splitlines() if l.strip()]
        title = title_lines[-1] if title_lines else query
        dl_id = next(
            (l for l in title_lines if re.fullmatch(r"[A-Za-z0-9_-]{11}", l.strip())),
            video_id,
        )

        _record_play(query, _clean_title(title), dl_id)
        _set_state(status="ready", title=title, error=None)
    except subprocess.TimeoutExpired:
        _set_state(status="error", error="Download timed out after 180s")
    except Exception as e:
        _set_state(status="error", error=str(e))


def _read_history():
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _read_liked():
    try:
        with open(LIKED_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _resolve_video_id(query: str) -> str | None:
    """Find a video id for an old history entry that has none."""
    try:
        out = subprocess.run(
            [YTDLP, "--skip-download", "--no-warnings", "--print", "id", f"ytsearch1:{query}"] + _extra_args(),
            capture_output=True, text=True, timeout=60,
        )
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", line):
                return line
    except Exception:
        pass
    return None


MIX_TTL = 600
_MIX_CACHE = {}


def _fetch_mix(seed_id: str):
    """Fetch YouTube's radio mix for a seed video — its 'similar songs'."""
    cached = _MIX_CACHE.get(seed_id)
    if cached and time.time() - cached[0] < MIX_TTL:
        return cached[1]
    url = f"https://www.youtube.com/watch?v={seed_id}&list=RD{seed_id}"
    cmd = [
        YTDLP,
        "--flat-playlist",
        "--no-warnings",
        "-I", "1:31",
        "--print", "%(id)s\t%(title)s",
        url,
    ] + _extra_args()
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or "").strip().splitlines()[-1] if (out.stderr or "").strip() else "yt-dlp failed")
    songs, seen = [], set()
    for line in (out.stdout or "").splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2 or not re.fullmatch(r"[A-Za-z0-9_-]{11}", parts[0]):
            continue
        vid, title = parts[0], parts[1].strip()
        if vid in seen or not title:
            continue
        seen.add(vid)
        songs.append({"video_id": vid, "title": title})
    _MIX_CACHE[seed_id] = (time.time(), songs)
    return songs


@app.route("/api/next", methods=["POST"])
def next_song():
    plays = _read_history()
    if not plays:
        return jsonify({"error": "Play something first — I need a song to base the next one on"}), 400

    seed = next((e for e in reversed(plays) if e.get("video_id")), None)
    if seed is None:
        seed_id = _resolve_video_id(plays[-1]["query"])
        seed_title = plays[-1].get("title") or plays[-1]["query"]
    else:
        seed_id = seed["video_id"]
        seed_title = seed.get("title") or seed["query"]
    if not seed_id:
        return jsonify({"error": "Couldn't find the last played song on YouTube"}), 502

    try:
        mix = _fetch_mix(seed_id)
    except Exception as e:
        return jsonify({"error": f"Could not fetch similar songs: {e}"}), 502
    if not mix:
        return jsonify({"error": "No similar songs found for the last track"}), 502

    played_titles = {(e.get("title") or "").lower() for e in plays}
    candidates = [
        s for s in mix
        if s["video_id"] != seed_id and s["title"].lower() not in played_titles
    ]
    pool = candidates[:25] or mix[1:25] or mix
    pick = random.choice(pool)

    threading.Thread(target=_download_song, args=(pick["title"], pick["video_id"]), daemon=True).start()
    return jsonify({"status": "downloading", "title": pick["title"], "based_on": seed_title})


@app.route("/api/liked", methods=["POST"])
def liked_song():
    liked = _read_liked()
    if not liked:
        return jsonify({"error": "No liked songs list found"}), 400

    pick = random.choice(liked)
    query = f"{pick['song']} {pick.get('artist') or ''}".strip()

    _set_state(status="downloading", query=query, error=None, title=None)
    threading.Thread(target=_download_song, args=(query,), daemon=True).start()
    return jsonify({"status": "downloading", "query": query})


@app.route("/api/play", methods=["POST"])
def play():
    data = request.get_json(force=True, silent=True) or {}
    query = (data.get("song") or "").strip()
    if not query:
        return jsonify({"error": "Song name is required"}), 400

    _set_state(status="downloading", query=query, error=None, title=None)
    threading.Thread(target=_download_song, args=(query,), daemon=True).start()
    return jsonify({"status": "downloading", "query": query})


@app.route("/api/status")
def status():
    with STATE_LOCK:
        return jsonify(dict(STATE))


@app.route("/stream/audio")
def stream_audio():
    if not os.path.exists(NOW_AUDIO):
        return jsonify({"error": "No track downloaded yet"}), 404
    resp = send_from_directory(STREAM_DIR, "now.m4a", conditional=True)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/stream/now.jpg")
def stream_art():
    if not os.path.exists(NOW_ART):
        return jsonify({"error": "No artwork yet"}), 404
    resp = send_from_directory(STREAM_DIR, "now.jpg", conditional=True)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/stream/now.mp4")
def stream_video():
    if not os.path.exists(NOW_VIDEO):
        return jsonify({"error": "No video yet"}), 404
    resp = send_from_directory(STREAM_DIR, "now.mp4", conditional=True)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/")
def index():
    resp = send_from_directory(app.static_folder, "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


if __name__ == "__main__":
    os.makedirs(STREAM_DIR, exist_ok=True)
    for name in ("app.log", "cloudflared.log"):
        _trim_log(os.path.join(BASE_DIR, name))
    threading.Thread(target=_log_rotator, daemon=True).start()
    app.run(host="0.0.0.0", port=8080)
