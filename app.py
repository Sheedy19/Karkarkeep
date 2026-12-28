"""Karikeep: paste a link, watch or listen in the browser. Uses yt-dlp + ffmpeg."""
import hmac
import os
import shutil
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, Response, abort, jsonify, request, send_file

app = Flask(__name__, static_folder=None)
CACHE = tempfile.mkdtemp(prefix="karikeep_")
TTL = 60 * 60            # temp files are deleted after 1 hour
MAX_SECONDS = 60 * 60    # longest video accepted
MAX_ACTIVE = 2           # simultaneous conversions
HOSTS = ("youtube.com", "youtu.be", "instagram.com", "facebook.com", "fb.watch", "tiktok.com")

jobs = {}
lock = threading.Lock()


@app.before_request
def require_password():
    """Keeps strangers out when the site is online."""
    password = os.environ.get("KARIKEEP_PASSWORD")
    if not password:
        if os.environ.get("KARIKEEP_HOSTED"):
            return Response("Set KARIKEEP_PASSWORD in your host's settings.", 503)
        return None
    auth = request.authorization
    if auth and hmac.compare_digest((auth.password or "").encode(), password.encode()):
        return None
    return Response("Password needed.", 401, {"WWW-Authenticate": 'Basic realm="Karikeep"'})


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
    if any(w in msg.lower() for w in ("login", "log in", "cookies", "private", "sign in")):
        return "This post is private or the site wants a login. See 'Cookies' in the README."
    return msg[:300]


def resolutions(info):
    """One entry per height. Label uses the short side, so vertical videos read right."""
    found = {}
    for f in info.get("formats") or [info]:
        h, w = f.get("height"), f.get("width")
        if h and f.get("vcodec") != "none":
            found[h] = f"{min(h, w or h)}p"
    return [{"height": h, "label": found[h]} for h in sorted(found, reverse=True)]


@app.get("/")
def home():
    return send_file(os.path.join(app.root_path, "index.html"))


@app.post("/api/info")
def info():
    try:
        url = clean_url((request.get_json(silent=True) or {}).get("url"))
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            data = ydl.extract_info(url, download=False)
    except Exception as e:
        return jsonify(error=friendly(e)), 400
    if data.get("_type") == "playlist":
        return jsonify(error="Paste a single video link, not a playlist or profile."), 400
    if data.get("is_live") or (data.get("duration") or 0) > MAX_SECONDS:
        return jsonify(error="Live streams and videos over 1 hour aren't supported."), 400
    return jsonify(title=data.get("title") or "Untitled", thumbnail=data.get("thumbnail"),
                   duration=data.get("duration"), resolutions=resolutions(data))


def run_job(job_id, url, kind, height):
    job = jobs[job_id]
    folder = os.path.join(CACHE, job_id)
    os.makedirs(folder)

    def hook(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d["status"] == "downloading" and total:
            job["progress"] = int(d["downloaded_bytes"] * 100 / total)

    def limit(data, *, incomplete):
        if data.get("is_live") or (data.get("duration") or 0) > MAX_SECONDS:
            return "too long"
        return None

    opts = ydl_opts(outtmpl=os.path.join(folder, "media.%(ext)s"), progress_hooks=[hook],
                    match_filter=limit)
    if kind == "mp3":
        opts["format"] = "ba/b"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                   "preferredquality": "192"}]
    else:
        pick = f"[height={height}]" if height else ""
        opts["format"] = f"bv*{pick}+ba/b{pick}/bv*{pick}"
        opts["format_sort"] = ["res", "vcodec:h264", "acodec:aac"]
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        path = os.path.join(folder, "media." + kind)
        if not os.path.exists(path):
            raise RuntimeError("No playable file was made. Try another resolution.")
        job.update(status="done", progress=100, path=path)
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
        height = int(body.get("height") or 0)
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e)), 400
    with lock:
        cleanup()
        if sum(j["status"] == "working" for j in jobs.values()) >= MAX_ACTIVE:
            return jsonify(error="Karikeep is busy. Try again in a moment."), 429
        job_id = uuid.uuid4().hex
        jobs[job_id] = {"status": "working", "progress": 0, "kind": kind, "time": time.time()}
    threading.Thread(target=run_job, args=(job_id, url, kind, height), daemon=True).start()
    return jsonify(id=job_id)


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    job = jobs.get(job_id) or abort(404)
    return jsonify({k: job.get(k) for k in ("status", "progress", "kind", "error")})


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
