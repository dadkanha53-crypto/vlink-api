"""Tiny personal video-link backend: probe a public link, list qualities, stream or serve it.

Runs yt-dlp + ffmpeg behind FastAPI. Public links only. No accounts, no cookies, no DRM.
"""
import os, re, json, time, shutil, hashlib, threading, mimetypes, urllib.parse, urllib.request
from typing import Optional

from fastapi import FastAPI, Request, Query
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse, PlainTextResponse, RedirectResponse
import yt_dlp

CACHE_DIR = os.environ.get("VDL_CACHE", "/tmp/vdl-cache")
os.makedirs(CACHE_DIR, exist_ok=True)

app = FastAPI(title="Link Downloader Backend", version="1.0")

UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Mobile Safari/537.36"

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "socket_timeout": 25,
    "retries": 1,
    "extractor_retries": 1,
    "http_headers": {"User-Agent": UA},
}

BLOCK_HINTS = [
    ("Sign in to confirm you", "This platform (usually YouTube) is blocking the server's IP. It cannot be fetched from a cloud host."),
    ("login required", "This link needs a login. The app only handles public links."),
    ("Private video", "This video is private."),
    ("This video is unavailable", "This video is unavailable."),
    ("members-only", "This is members-only content. The app only handles free, public links."),
    ("Unsupported URL", "This link is not a video page this server understands."),
]


def human_size(n):
    if not n:
        return None
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0


def friendly_error(msg: str):
    low = msg.lower()
    for needle, friendly in BLOCK_HINTS:
        if needle.lower() in low:
            return friendly
    if "rate-limit" in low or "rate limit" in low:
        return "This platform is rate-limiting the server right now (Instagram does this to anonymous requests). Try again in a few minutes, or use the app's on-device mode."
    if "subscriber" in low or "paid" in low or "premium" in low:
        return "This link needs a paid subscription. The app only handles free, public links."
    return "Could not read this link: " + msg.strip().splitlines()[0][:300]


def head_info(url):
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            n = int(r.headers.get("Content-Length") or 0)
            return ct, n
    except Exception:
        return "", 0


MEDIA_TYPES = ("video/", "audio/", "application/mp4", "application/octet-stream", "application/x-mpegurl")


def direct_result(url):
    ct, size = head_info(url)
    if not ct.startswith(MEDIA_TYPES) and ct not in ("application/octet-stream",):
        return None
    ext = "mp4"
    for e in ("mp4", "webm", "mkv", "mov", "m4a", "mp3"):
        if url.lower().split("?")[0].endswith("." + e):
            ext = e
    name = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "video"
    return {
        "ok": True,
        "title": name,
        "duration": None,
        "duration_text": "",
        "thumbnail": None,
        "uploader": "",
        "platform": "direct file",
        "webpage_url": url,
        "is_live": False,
        "formats": [{"format_spec": "direct", "kind": "audio" if ext in ("m4a", "mp3") else "video",
                     "height": 0, "label": "Original", "container": ext, "codec": "",
                     "fps": None, "size_bytes": size or None, "size_text": human_size(size),
                     "needs_merge": False, "protocol": "https"}],
    }


def probe(url: str):
    opts = dict(BASE_OPTS)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def pick_formats(info):
    """Turn yt-dlp formats into the short list the phone shows."""
    duration = info.get("duration") or 0
    videos = {}
    audios = []
    progressive = {}
    for f in info.get("formats") or []:
        if f.get("ext") in ("mhtml", "none") or f.get("format_note") == "storyboard":
            continue
        if f.get("protocol") in ("mhtml", "images"):
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        if vcodec == "none" and acodec == "none":
            # Direct file links (generic extractor) report no codecs.
            e = (f.get("ext") or "").lower()
            if e in ("mp4", "webm", "mkv", "mov", "m4v", "flv", "avi", "3gp"):
                vcodec = "unknown"
            elif e in ("m4a", "mp3", "opus", "ogg", "aac", "wav"):
                acodec = "unknown"
        size = f.get("filesize") or f.get("filesize_approx")
        if not size and f.get("tbr") and duration:
            size = int(f["tbr"] * 1000 / 8 * duration)
        height = f.get("height") or 0
        if vcodec != "none" and acodec != "none":
            # progressive single file: best of its kind per height
            if height and (height not in progressive or (size or 0) > (progressive[height]["size"] or 0)):
                progressive[height] = {"id": f.get("format_id") or "0", "size": size, "ext": f.get("ext"), "codec": vcodec,
                                       "height": height, "fps": f.get("fps"), "tbr": f.get("tbr"),
                                       "proto": f.get("protocol") or ""}
        elif vcodec != "none":
            cur = videos.get(height)
            if cur is None or (f.get("tbr") or 0) > (cur.get("tbr") or 0):
                videos[height] = {"id": f.get("format_id") or "0", "size": size, "ext": f.get("ext"), "codec": vcodec,
                                  "height": height, "fps": f.get("fps"), "tbr": f.get("tbr"),
                                  "proto": f.get("protocol") or ""}
        elif acodec != "none":
            audios.append({"id": f.get("format_id") or "0", "size": size, "ext": f.get("ext"), "codec": acodec,
                           "abr": f.get("abr") or 0, "tbr": f.get("tbr")})

    best_audio = max(audios, key=lambda a: a.get("abr") or 0) if audios else None
    out = []
    for height in sorted(videos.keys(), reverse=True):
        v = videos[height]
        if height in progressive:
            total = progressive[height]["size"]
            out.append({"format_spec": progressive[height]["id"], "kind": "video", "height": height,
                        "protocol": progressive[height].get("proto", ""),
                        "label": (f"{height}p" if height else "Original"), "container": progressive[height]["ext"], "codec": progressive[height]["codec"],
                        "fps": progressive[height]["fps"], "size_bytes": total, "size_text": human_size(total),
                        "needs_merge": False})
        else:
            total = (v["size"] or 0) + ((best_audio or {}).get("size") or 0) or None
            out.append({"format_spec": f"{v['id']}+{best_audio['id']}" if best_audio else v["id"], "kind": "video",
                        "protocol": v.get("proto", ""),
                        "height": height, "label": (f"{height}p" if height else "Original"), "container": "mp4", "codec": v["codec"],
                        "fps": v["fps"], "size_bytes": total, "size_text": human_size(total),
                        "needs_merge": bool(best_audio)})
    if best_audio:
        out.append({"format_spec": best_audio["id"], "kind": "audio", "height": 0,
                    "protocol": best_audio.get("proto", ""), "label": "Audio only",
                    "container": best_audio["ext"], "codec": best_audio["codec"], "fps": None,
                    "size_bytes": best_audio["size"], "size_text": human_size(best_audio["size"]),
                    "needs_merge": False})
    return out


def head_size(url):
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            n = int(r.headers.get("Content-Length") or 0)
            return n or None
    except Exception:
        return None


def fill_sizes(info, formats):
    by_id = {f.get("format_id"): f for f in (info.get("formats") or [])}
    heads = 0
    for item in formats:
        if item.get("size_bytes") or item.get("needs_merge"):
            continue
        f = by_id.get(item.get("format_spec"))
        if not f or not f.get("url"):
            continue
        if heads >= 2:
            break
        heads += 1
        n = head_size(f["url"])
        if n:
            item["size_bytes"] = n
            item["size_text"] = human_size(n)
    return formats


@app.get("/")
def root():
    return {"ok": True, "service": "link-downloader", "docs": "/api/probe?url=..."}


@app.get("/api/probe")
def api_probe(url: str = Query(..., min_length=8)):
    started = time.time()
    host = urllib.parse.urlparse(url).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        return JSONResponse(status_code=200, content={
            "ok": False, "error_code": "blocked",
            "error": "YouTube cloud server se nahi khulta. App ise phone engine se kholta hai."})

    info = None
    error = ""
    try:
        info = probe(url)
    except Exception as e:
        error = str(e)
        low = error.lower()
        if "keyerror" in low and "title" in low:
            # a page with no <title> must not kill the scan
            try:
                with yt_dlp.YoutubeDL(dict(BASE_OPTS, ignoreerrors=True)) as ydl:
                    info = ydl.extract_info(url, download=False, process=False)
            except Exception:
                info = None

    if info is None:
        d = direct_result(url)
        if d:
            return d
        return JSONResponse(status_code=200, content=classify(error, url))

    formats = fill_sizes(info, pick_formats(info))
    if not formats:
        d = direct_result(url)
        if d:
            return d
        return JSONResponse(status_code=200, content={
            "ok": False, "error_code": "webpage",
            "error": "Is page par koi video nahi mila. Browser mein kholkar check karein."})

    return {
        "ok": True,
        "title": info.get("title") or info.get("id") or host or "Video",
        "duration": info.get("duration"),
        "duration_text": fmt_duration(info.get("duration")),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader") or info.get("channel") or "",
        "platform": (info.get("extractor_key") or "").lower(),
        "webpage_url": info.get("webpage_url") or url,
        "is_live": bool(info.get("is_live")),
        "formats": formats,
        "took_ms": int((time.time() - started) * 1000),
    }


def classify(error, url):
    low = (error or "").lower()
    if "404" in low or "not found" in low:
        return {"ok": False, "error_code": "notfound",
                "error": "Ye link nahi mila (404). Link dobara check karein."}
    if "sign in" in low or "login" in low or "private" in low:
        return {"ok": False, "error_code": "login",
                "error": "Ye link login maangta hai. App sirf public links ke liye hai."}
    if "unsupported url" in low or "no video" in low:
        return {"ok": False, "error_code": "webpage",
                "error": "Ye link ek webpage hai, video page nahi. Browser mein kholkar check karein."}
    return {"ok": False, "error_code": "error", "error": friendly_error(error)}


def fmt_duration(sec):
    if not sec:
        return ""
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def direct_url(info, spec):
    """Resolve a format spec to a direct media URL (single stream only)."""
    fid = spec.split("+")[0]
    for f in info.get("formats") or []:
        if f.get("format_id") == fid and f.get("url"):
            return f
    return None


def is_hls(f):
    proto = (f.get("protocol") or "").lower()
    url = (f.get("url") or "").lower()
    return "m3u8" in proto or "m3u8" in url or "hls" in proto


def proxy_stream(media_url: str, request: Request, filename: Optional[str] = None):
    headers = {"User-Agent": UA}
    rng = request.headers.get("range")
    if rng:
        headers["Range"] = rng
    req = urllib.request.Request(media_url, headers=headers)
    upstream = urllib.request.urlopen(req, timeout=30)
    status = upstream.getcode()
    out_headers = {}
    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        v = upstream.headers.get(h)
        if v:
            out_headers[h] = v
    out_headers.setdefault("Accept-Ranges", "bytes")
    if filename:
        out_headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    media_type = out_headers.pop("Content-Type", "application/octet-stream")

    def body():
        try:
            while True:
                chunk = upstream.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            upstream.close()

    return StreamingResponse(body(), status_code=status, headers=out_headers, media_type=media_type)


def safe_name(info, ext="mp4"):
    base = re.sub(r"[^\w\s.-]", "", info.get("title") or "video").strip()[:80] or "video"
    return f"{base}.{ext}"


@app.get("/api/stream")
def api_stream(url: str, format_spec: Optional[str] = None, height: int = 0, request: Request = None):
    """Stream a single playable file (progressive if the platform has one)."""
    try:
        info = probe(url)
    except Exception as e:
        return JSONResponse(status_code=502, content={"ok": False, "error": friendly_error(str(e))})
    cand = None
    if format_spec:
        cand = direct_url(info, format_spec)
    if cand is None and height:
        best = None
        for f in info.get("formats") or []:
            if (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") != "none" and (f.get("height") or 0) <= height:
                if best is None or (f.get("height") or 0) > (best.get("height") or 0):
                    best = f
        cand = best
    if cand is None:
        for f in info.get("formats") or []:
            if (f.get("vcodec") or "none") != "none" and (f.get("acodec") or "none") != "none":
                if cand is None or (f.get("height") or 0) > (cand.get("height") or 0):
                    cand = f
    if cand is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "No single-file stream available. Use download."})
    if is_hls(cand):
        # hand the player the real playlist; its segments come straight from the CDN
        return RedirectResponse(cand["url"], status_code=302)
    return proxy_stream(cand["url"], request)


_merge_locks = {}
_merge_state = {}


def cache_path(url, spec):
    key = hashlib.sha1(f"{url}|{spec}".encode()).hexdigest()[:16]
    return key


@app.get("/api/download")
def api_download(url: str, format_spec: str, kind: str = "video", request: Request = None):
    """Serve a finished file. Single-stream formats are proxied; split ones are merged once and cached."""
    try:
        info = probe(url)
    except Exception as e:
        return JSONResponse(status_code=502, content={"ok": False, "error": friendly_error(str(e))})
    f = direct_url(info, format_spec)
    if f is not None and "+" not in format_spec and not is_hls(f):
        ext = f.get("ext") or "mp4"
        return proxy_stream(f["url"], request, filename=safe_name(info, ext))

    key = cache_path(url, format_spec)
    ext = "m4a" if kind == "audio" else "mp4"
    final = os.path.join(CACHE_DIR, f"{key}.{ext}")
    if not os.path.exists(final):
        lock = _merge_locks.setdefault(key, threading.Lock())
        with lock:
            if not os.path.exists(final):
                outtmpl = os.path.join(CACHE_DIR, f"{key}.%(ext)s")
                opts = dict(BASE_OPTS)
                opts.update({"format": format_spec, "outtmpl": outtmpl, "merge_output_format": ext,
                             "noprogress": True, "concurrent_fragment_downloads": 4})
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
                made = [p for p in os.listdir(CACHE_DIR) if p.startswith(key + ".")]
                if not made:
                    return JSONResponse(status_code=500, content={"ok": False, "error": "Download failed on the server."})
                pick = os.path.join(CACHE_DIR, made[0])
                if pick != final:
                    shutil.move(pick, final)
    return FileResponse(final, media_type="video/mp4" if ext == "mp4" else "audio/mp4",
                        filename=safe_name(info, ext))


@app.get("/api/thumb")
def api_thumb(url: str, request: Request = None):
    try:
        info = probe(url)
    except Exception:
        return PlainTextResponse("no thumb", status_code=404)
    t = info.get("thumbnail")
    if not t:
        return PlainTextResponse("no thumb", status_code=404)
    try:
        return proxy_stream(t, request)
    except Exception:
        return PlainTextResponse("no thumb", status_code=404)


@app.get("/healthz")
def health():
    return {"ok": True, "ts": int(time.time()), "ytdlp": yt_dlp.version.__version__}
