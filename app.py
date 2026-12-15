import base64
import secrets
import os
import sys
import re
import uuid
import time
import shutil
import threading
import subprocess
from typing import List, Dict, Any
from fastapi import FastAPI, Request, UploadFile, File, Form, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, Response
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps
import yt_dlp

app = FastAPI()


@app.middleware("http")
async def require_basic_auth(request: Request, call_next):
    expected_user = os.getenv("APP_USER", "admin")
    expected_pass = os.getenv("APP_PASSWORD", "")
    if not expected_pass:
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
            username, _, password = decoded.partition(":")
            if secrets.compare_digest(username, expected_user) and secrets.compare_digest(password, expected_pass):
                return await call_next(request)
        except Exception:
            pass

    return Response(
        content="Unauthorized",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Personal Media Utility"'},
    )


templates = Jinja2Templates(directory="templates")

TMP_DIR = "/tmp/media_work"
COOKIE_FILE = "/tmp/cookies.txt"
os.makedirs(TMP_DIR, exist_ok=True)

JOBS: Dict[str, Dict[str, Any]] = {}


def init_cookies_from_env():
    parts = [
        os.getenv("YT_COOKIES", "").strip(),
        os.getenv("YT_COOKIES_2", "").strip(),
        os.getenv("YT_COOKIES_3", "").strip(),
    ]
    combined = "\n".join(p for p in parts if p)
    if combined:
        if not combined.startswith("# Netscape HTTP Cookie File"):
            combined = "# Netscape HTTP Cookie File\n" + combined
        with open(COOKIE_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(combined + "\n")


init_cookies_from_env()


def cleanup_files(*paths: str):
    for path in paths:
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


def cleanup_stale_jobs():
    now = time.time()
    stale_ids = [jid for jid, job in JOBS.items() if now - job.get("updated_at", now) > 1800]
    for jid in stale_ids:
        job = JOBS.pop(jid, None)
        if job and job.get("files"):
            cleanup_files(*job["files"])


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", name).strip("_")
    return cleaned[:80] or "download"


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    has_cookies = os.path.exists(COOKIE_FILE) and os.path.getsize(COOKIE_FILE) > 0
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"has_cookies": has_cookies},
    )


@app.post("/api/upload-cookies")
def upload_cookies(file: UploadFile = File(...)):
    content = file.file.read()
    if not content.strip():
        raise HTTPException(status_code=400, detail="Uploaded cookies file is empty.")
    with open(COOKIE_FILE, "wb") as f:
        f.write(content)
    return {"status": "ok", "message": "cookies.txt saved on server."}


@app.post("/api/update-ytdlp")
def update_ytdlp():
    try:
        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "-U",
                "yt-dlp[default]",
                "bgutil-ytdlp-pot-provider",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise HTTPException(status_code=500, detail=res.stderr[-300:] or "Update failed.")
        ver = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True,
            text=True,
        )
        return {
            "status": "ok",
            "message": f"Updated yt-dlp to {ver.stdout.strip() or 'latest'}!",
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def run_download_worker(job_id: str, url: str, mode: str, quality: str):
    out_template = os.path.join(TMP_DIR, f"{job_id}_%(title).60s.%(ext)s")

    def progress_hook(d: Dict[str, Any]):
        job = JOBS.get(job_id)
        if not job:
            return
        job["updated_at"] = time.time()
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            frag_idx = d.get("fragment_index") or 0
            frag_cnt = d.get("fragment_count") or 0

            if total > 0:
                pct = round((downloaded / total) * 100, 1)
            elif frag_cnt > 0:
                pct = round((frag_idx / frag_cnt) * 100, 1)
            else:
                pct = min(job.get("progress", 5.0) + 1.5, 95.0)

            speed = (d.get("_speed_str") or "").strip()
            eta = (d.get("_eta_str") or "").strip()
            info_dict = d.get("info_dict") or {}
            vcodec = info_dict.get("vcodec", "none")
            stream_label = "Downloading video" if (mode == "video" and vcodec != "none") else "Downloading audio"
            detail = f"{stream_label} ({pct:.0f}%)"
            if speed:
                detail += f" • {speed}"
            if eta:
                detail += f" • ETA {eta}"
            job["status"] = "downloading"
            job["progress"] = max(2.0, min(pct, 99.0))
            job["stage"] = detail
        elif status == "finished":
            job["status"] = "processing"
            job["progress"] = 99.0
            job["stage"] = "Merging & embedding cover art..."

    base_opts: Dict[str, Any] = {
        "outtmpl": out_template,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "noplaylist": True,
        "concurrent_fragment_downloads": 4,
        "progress_hooks": [progress_hook],
        "js_runtimes": {"node": {}},
        "extractor_args": {
            "youtubepot-bgutilhttp": {
                "base_url": ["http://127.0.0.1:4416"],
            },
        },
    }
    if os.path.exists(COOKIE_FILE) and os.path.getsize(COOKIE_FILE) > 0:
        base_opts["cookiefile"] = COOKIE_FILE

    if mode == "audio":
        # Always pull the highest-bitrate audio stream available and encode at best quality (320k / VBR 0)
        mp3_quality = "0" if quality in {"best", "320"} else quality
        ydl_opts = {
            **base_opts,
            "writethumbnail": True,
            "format": "bestaudio/best",
            "format_sort": ["abr", "asr"],
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": mp3_quality,
                },
                {
                    "key": "FFmpegMetadata",
                    "add_metadata": True,
                },
                {
                    "key": "EmbedThumbnail",
                    "already_have_thumbnail": False,
                },
            ],
        }
    else:
        # Allow high-bitrate VP9/AV1/H.264 streams + highest bitrate audio, merged cleanly into MP4
        if quality == "best":
            fmt = "bestvideo+bestaudio/best"
        else:
            height = quality if quality in {"360", "480", "720", "1080", "1440", "2160"} else "1080"
            fmt = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"

        ydl_opts = {
            **base_opts,
            "writethumbnail": True,
            "format": fmt,
            "format_sort": ["res", "fps", "vbr", "abr"],
            "merge_output_format": "mp4",
            "postprocessors": [
                {
                    "key": "FFmpegMetadata",
                    "add_metadata": True,
                },
                {
                    "key": "EmbedThumbnail",
                    "already_have_thumbnail": False,
                },
            ],
        }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = safe_name(info.get("title", "media"))

        created = [
            os.path.join(TMP_DIR, f)
            for f in os.listdir(TMP_DIR)
            if f.startswith(f"{job_id}_")
        ]
        if not created:
            raise RuntimeError("No output file produced.")

        media_files = [
            f for f in created
            if os.path.splitext(f)[1].lower() in {".mp3", ".mp4", ".m4a", ".webm", ".mkv"}
        ]
        file_path = media_files[0] if media_files else created[0]
        ext = os.path.splitext(file_path)[1]

        JOBS[job_id].update({
            "status": "ready",
            "progress": 100.0,
            "stage": "Ready! Starting browser download...",
            "file_path": file_path,
            "filename": f"{title}{ext}",
            "files": created,
            "updated_at": time.time(),
        })
    except Exception as exc:
        leftovers = [
            os.path.join(TMP_DIR, f)
            for f in os.listdir(TMP_DIR)
            if f.startswith(f"{job_id}_")
        ]
        cleanup_files(*leftovers)
        JOBS[job_id].update({
            "status": "error",
            "progress": 0.0,
            "stage": str(exc),
            "updated_at": time.time(),
        })


@app.post("/api/start-download")
def start_download(
    url: str = Form(...),
    mode: str = Form("audio"),
    quality: str = Form("best"),
):
    cleanup_stale_jobs()
    job_id = uuid.uuid4().hex[:8]
    JOBS[job_id] = {
        "status": "starting",
        "progress": 2.0,
        "stage": "Connecting to media source...",
        "updated_at": time.time(),
    }
    thread = threading.Thread(
        target=run_download_worker,
        args=(job_id, url.strip(), mode, quality),
        daemon=True,
    )
    thread.start()
    return {"job_id": job_id}


@app.get("/api/job-status/{job_id}")
def job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job expired or not found.")
    return {
        "status": job["status"],
        "progress": job["progress"],
        "stage": job["stage"],
        "filename": job.get("filename", ""),
    }


@app.get("/api/job-file/{job_id}")
def job_file(job_id: str, background_tasks: BackgroundTasks):
    job = JOBS.pop(job_id, None)
    if not job or job.get("status") != "ready" or not os.path.exists(job.get("file_path", "")):
        raise HTTPException(status_code=404, detail="File not ready or already downloaded.")
    background_tasks.add_task(cleanup_files, *job.get("files", [job["file_path"]]))
    return FileResponse(job["file_path"], filename=job["filename"])


@app.post("/api/convert-audio")
def convert_video_to_audio(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    bitrate: str = Form("320k"),
):
    if bitrate not in {"128k", "256k", "320k"}:
        bitrate = "320k"

    job_id = uuid.uuid4().hex[:8]
    ext = os.path.splitext(file.filename or "input.mp4")[1] or ".mp4"
    base_name = safe_name(os.path.splitext(file.filename or "audio")[0])
    in_path = os.path.join(TMP_DIR, f"{job_id}_in{ext}")
    out_path = os.path.join(TMP_DIR, f"{job_id}_{base_name}_{bitrate}.mp3")

    with open(in_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    cmd = [
        "ffmpeg", "-y", "-i", in_path,
        "-vn", "-acodec", "libmp3lame", "-b:a", bitrate,
        out_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not os.path.exists(out_path):
        cleanup_files(in_path, out_path)
        raise HTTPException(status_code=500, detail="Audio conversion failed.")

    background_tasks.add_task(cleanup_files, in_path, out_path)
    return FileResponse(
        out_path,
        media_type="audio/mpeg",
        filename=f"{base_name}_{bitrate}.mp3",
    )


@app.post("/api/compress-video")
def compress_video(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    crf: str = Form("28"),
):
    if crf not in {"24", "28", "32"}:
        crf = "28"

    job_id = uuid.uuid4().hex[:8]
    ext = os.path.splitext(file.filename or "input.mp4")[1] or ".mp4"
    base_name = safe_name(os.path.splitext(file.filename or "video")[0])
    in_path = os.path.join(TMP_DIR, f"{job_id}_in{ext}")
    out_path = os.path.join(TMP_DIR, f"{job_id}_{base_name}_compressed.mp4")

    with open(in_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    cmd = [
        "ffmpeg", "-y", "-i", in_path,
        "-vf", "scale='min(1280,iw)':-2",
        "-vcodec", "libx264", "-crf", crf, "-preset", "ultrafast",
        "-acodec", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not os.path.exists(out_path):
        cleanup_files(in_path, out_path)
        raise HTTPException(status_code=500, detail="Video compression failed.")

    background_tasks.add_task(cleanup_files, in_path, out_path)
    return FileResponse(
        out_path,
        media_type="video/mp4",
        filename=f"{base_name}_compressed.mp4",
    )


@app.post("/api/images-to-pdf")
def images_to_pdf(
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
):
    job_id = uuid.uuid4().hex[:8]
    temp_paths = []
    pil_images = []

    try:
        for idx, upload in enumerate(files):
            in_path = os.path.join(TMP_DIR, f"{job_id}_img_{idx}")
            with open(in_path, "wb") as f:
                shutil.copyfileobj(upload.file, f)
            temp_paths.append(in_path)

            with Image.open(in_path) as raw_img:
                img = ImageOps.exif_transpose(raw_img).convert("RGB")
                img.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
                pil_images.append(img)

        if not pil_images:
            raise HTTPException(status_code=400, detail="No valid images uploaded.")

        out_pdf = os.path.join(TMP_DIR, f"{job_id}_document.pdf")
        temp_paths.append(out_pdf)
        pil_images[0].save(
            out_pdf,
            "PDF",
            resolution=150.0,
            save_all=True,
            append_images=pil_images[1:],
        )

        background_tasks.add_task(cleanup_files, *temp_paths)
        return FileResponse(
            out_pdf,
            media_type="application/pdf",
            filename="combined_document.pdf",
        )
    except Exception as exc:
        cleanup_files(*temp_paths)
        raise HTTPException(status_code=400, detail=str(exc))
