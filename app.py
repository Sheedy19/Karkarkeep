"""Karikeep: paste a link, watch or listen in the browser. Uses yt-dlp + ffmpeg."""
import hashlib
import hmac
import os
import shutil
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, abort, jsonify, request, send_file, session

app = Flask(__name__, static_folder=None)
CACHE = tempfile.mkdtemp(prefix="karikeep_")
TTL = 60 * 60            # temp files are deleted after 1 hour
MAX_SECONDS = 60 * 60    # longest video accepted
MAX_ACTIVE = 2           # simultaneous conversions
HOSTS = ("youtube.com", "youtu.be", "instagram.com", "facebook.com", "fb.watch", "tiktok.com")

jobs = {}
lock = threading.Lock()


PASSWORD = os.environ.get("KARIKEEP_PASSWORD", "")
app.secret_key = hashlib.sha256(("karikeep:" + PASSWORD).encode()).digest()
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")))
fails = []


def logged_in():
    return not PASSWORD or session.get("ok") is True


@app.before_request
def require_password():
    if request.path.startswith(("/api/jobs", "/media/")) and not logged_in():
        return jsonify(error="Please enter the password."), 401


@app.get("/api/me")
def me():
    return jsonify(ok=logged_in())


@app.post("/api/login")
def login():
    now = time.time()
    fails[:] = [t for t in fails if now - t < 300]
    if len(fails) >= 10:
        return jsonify(error="Too many tries. Wait 5 minutes."), 429
    given = str((request.get_json(silent=True) or {}).get("password", ""))
    if not hmac.compare_digest(given.encode(), PASSWORD.encode()):
        fails.append(now)
        return jsonify(error="Wrong password."), 401
    session.permanent = True
    session["ok"] = True
    return jsonify(ok=True)


def clean_url(raw):
    url = (raw or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not any(host == h or host.endswith("." + h) for h in HOSTS):
        raise ValueError("Only YouTube, Instagram, Facebook and TikTok links work here.")
    return url


def ydl_opts(**extra):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "allowed_extractors": ["youtube.*", "instagram.*", "facebook.*", "tiktok.*", r"vm\.tiktok"],
        # YouTube needs a JavaScript runtime
        "js_runtimes": {"deno": {}, "node": {}},
    }
    cookies = os.environ.get("KARIKEEP_COOKIES")
    if cookies:
        opts["cookiefile"] = cookies
    opts.update(extra)
    return opts


def friendly(err):
    msg = str(err).replace("ERROR: ", "")
    if "not a bot" in msg.lower():
        return "The site is blocking this server. Try another site, or run Karikeep at home."
    if any(w in msg.lower() for w in ("login", "log in", "cookies", "private", "sign in")):
        return "This post is private or the site wants a login. See 'Cookies' in the README."
    return msg[:300]


@app.get("/")
def home():
    return send_file(os.path.join(app.root_path, "index.html"))


def run_job(job_id, url, kind, quality):
    job = jobs[job_id]
    folder = os.path.join(CACHE, job_id)
    os.makedirs(folder)

    def hook(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d["status"] == "downloading" and total:
            job["progress"] = int(d["downloaded_bytes"] * 100 / total)

    opts = ydl_opts(outtmpl=os.path.join(folder, "media.%(ext)s"), progress_hooks=[hook])
    if kind == "mp3":
        opts["format"] = "ba/b"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                   "preferredquality": "192"}]
    else:
        opts["format"] = "bv*+ba/b"
        # "res" is the short side, so this also works for vertical videos
        res = f"res:{quality}" if quality else "res"
        opts["format_sort"] = [res, "vcodec:h264", "acodec:aac"]
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
            if data.get("_type") == "playlist":
                raise ValueError("Paste a single video link, not a playlist or profile.")
            if data.get("is_live") or (data.get("duration") or 0) > MAX_SECONDS:
                raise ValueError("Live streams and videos over 1 hour aren't supported.")
            done = ydl.process_ie_result(data, download=True)
        path = os.path.join(folder, "media." + kind)
        if not os.path.exists(path):
            raise RuntimeError("No playable file was made. Try another quality.")
        sides = [s for s in (done.get("width"), done.get("height")) if s]
        got = f"{min(sides)}p" if kind == "mp4" and sides else ""
        job.update(status="done", progress=100, path=path, got=got,
                   title=done.get("title") or "Untitled")
    except Exception as e:
        job.update(status="error", error=friendly(e))
    job["time"] = time.time()


@app.post("/api/jobs")
def create_job():
    body = request.get_json(silent=True) or {}
    try:
        url = clean_url(body.get("url"))
        kind = body.get("kind")
        if kind not in ("mp3", "mp4"):
            raise ValueError("Choose MP3 or MP4.")
        quality = {"480p": 480, "720p": 720, "1080p": 1080}.get(body.get("quality"), 0)
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e)), 400
    with lock:
        cleanup()
        if sum(j["status"] == "working" for j in jobs.values()) >= MAX_ACTIVE:
            return jsonify(error="Karikeep is busy. Try again in a moment."), 429
        job_id = uuid.uuid4().hex
        jobs[job_id] = {"status": "working", "progress": 0, "kind": kind, "time": time.time()}
    threading.Thread(target=run_job, args=(job_id, url, kind, quality), daemon=True).start()
    return jsonify(id=job_id)


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    job = jobs.get(job_id) or abort(404)
    return jsonify({k: job.get(k) for k in ("status", "progress", "kind", "error", "title", "got")})


@app.get("/media/<job_id>")
def media(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        abort(404)
    # conditional=True enables Range requests, so seeking works
    resp = send_file(job["path"], conditional=True,
                     mimetype="audio/mpeg" if job["kind"] == "mp3" else "video/mp4")
    resp.headers["Content-Disposition"] = "inline"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def cleanup():
    for job_id, job in list(jobs.items()):
        if job["status"] != "working" and time.time() - job["time"] > TTL:
            shutil.rmtree(os.path.join(CACHE, job_id), ignore_errors=True)
            jobs.pop(job_id, None)


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg is not installed or not on PATH. See the README.")
    app.run(host="127.0.0.1", port=5000, threaded=True)
