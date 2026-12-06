import os
import sys
import uuid
import glob
import time
import shutil
import subprocess
from pathlib import Path
from fastapi import FastAPI, Request, Form, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.templating import Jinja2Templates

app = FastAPI(title="Personal Media Downloader")
templates = Jinja2Templates(directory="templates")

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

# Change this PIN for your Admin Panel updates
ADMIN_PIN = "1234"


def cleanup_old_files(max_age_seconds: int = 3600):
    """Deletes temporary files older than 1 hour to keep disk space clean."""
    now = time.time()
    for f in DOWNLOAD_DIR.glob("*"):
        if f.is_file() and (now - f.stat().st_mtime) > max_age_seconds:
            try:
                f.unlink()
            except OSError:
                pass


def remove_file(path: str):
    """Deletes a specific file right after it finishes downloading to iPhone/PC."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def get_ytdlp_version() -> str:
    try:
        res = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True, text=True, check=True
        )
        return res.stdout.strip()
    except Exception:
        return "Unknown"


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    cleanup_old_files()
    return templates.TemplateResponse(
        "index.html",
        {"request": request, "ytdlp_version": get_ytdlp_version()}
    )


@app.post("/download")
async def download_media(
    background_tasks: BackgroundTasks,
    url: str = Form(...),
    media_type: str = Form(...),  # "audio" or "video"
    quality: str = Form(...)      # "128", "256", "320" OR "360", "480", "720", "1080", "1440", "2160"
):
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Invalid URL provided.")

    job_id = str(uuid.uuid4())[:8]
    output_template = str(DOWNLOAD_DIR / f"%(title).80s_{job_id}.%(ext)s")

    # Base yt-dlp command using the active Python environment
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--js-runtimes", "node",
        "-o", output_template
    ]

    if media_type == "audio":
        # Validate bitrate
        bitrate = quality if quality in {"128", "256", "320"} else "192"
        cmd.extend([
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", f"{bitrate}k",
            url
        ])
    else:
        # Video resolution mapping (includes 2K = 1440p and 4K = 2160p)
        height_map = {
            "360": "360",
            "480": "480",
            "720": "720",
            "1080": "1080",
            "1440": "1440",  # 2K
            "2160": "2160",  # 4K
        }
        max_h = height_map.get(quality, "1080")

        # Prefer H.264/AAC mp4 for seamless iPhone playback; fallback to best available for 2K/4K
        fmt = (
            f"bestvideo[height<={max_h}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
            f"bestvideo[height<={max_h}]+bestaudio/"
            f"best[height<={max_h}]"
        )
        cmd.extend([
            "-f", fmt,
            "--merge-output-format", "mp4",
            url
        ])

    try:
        process = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if process.returncode != 0:
            error_msg = process.stderr.strip().splitlines()[-1] if process.stderr else "Download failed."
            raise HTTPException(status_code=500, detail=f"Engine error: {error_msg}")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Download timed out (limit: 10 minutes).")

    # Locate the generated file using the unique job_id
    matched_files = glob.glob(str(DOWNLOAD_DIR / f"*_{job_id}.*"))
    if not matched_files:
        raise HTTPException(status_code=500, detail="File was processed but could not be located.")

    final_path = matched_files[0]
    # Clean filename for the browser download prompt (strip the _job_id suffix)
    clean_name = os.path.basename(final_path).replace(f"_{job_id}", "")

    # Schedule deletion after the browser finishes receiving the file
    background_tasks.add_task(remove_file, final_path)

    return FileResponse(
        path=final_path,
        filename=clean_name,
        media_type="application/octet-stream"
    )


@app.post("/admin/update-engine")
async def update_engine(pin: str = Form(...), channel: str = Form("stable")):
    if pin != ADMIN_PIN:
        return JSONResponse(status_code=403, content={"status": "error", "message": "Invalid Admin PIN."})

    # Supports both stable PyPI release and nightly pre-release (useful when YouTube updates break extractors)
    pkg = "yt-dlp[default]"
    cmd = [sys.executable, "-m", "pip", "install", "-U"]
    if channel == "nightly":
        cmd.append("--pre")
    cmd.append(pkg)

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=180)
        new_version = get_ytdlp_version()
        return {
            "status": "success",
            "version": new_version,
            "log": res.stdout.strip().splitlines()[-3:]
        }
    except subprocess.CalledProcessError as e:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": e.stderr or "Update failed."}
        )