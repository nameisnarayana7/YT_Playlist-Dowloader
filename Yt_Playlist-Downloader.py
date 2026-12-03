from pathlib import Path
from threading import Lock, Thread
from typing import Any
from urllib.parse import parse_qs, urlparse

import uvicorn
import imageio_ffmpeg
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from yt_dlp import YoutubeDL


APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"
app = FastAPI(title="YouTube Playlist Downloader")
app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")

_state_lock = Lock()
_download_state: dict[str, Any] = {
    "status": "idle",
    "percent": 0.0,
    "title": "",
    "error": "",
    "output_dir": "",
}


class DownloadRequest(BaseModel):
    url: str
    output_dir: str | None = None


def validate_playlist_url(url: str) -> str:
    parsed = urlparse(url.strip())
    allowed_hosts = {
        "youtube.com",
        "www.youtube.com",
        "music.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
    host = (parsed.hostname or "").rstrip(".").lower()
    playlist_id = parse_qs(parsed.query).get("list", [""])[0]

    if parsed.scheme not in {"http", "https"} or host not in allowed_hosts:
        raise ValueError("Enter a valid YouTube playlist URL.")
    if not playlist_id:
        raise ValueError("The URL must include a YouTube playlist ID (list=...).")
    return url.strip()


def _update_progress(progress: dict[str, Any]) -> None:
    status = progress.get("status")
    with _state_lock:
        if status == "downloading":
            percent_text = progress.get("_percent_str", "0%")
            try:
                percent = float(str(percent_text).strip().rstrip("%"))
            except ValueError:
                percent = 0.0
            info = progress.get("info_dict")
            title = info.get("title", "") if isinstance(info, dict) else ""
            _download_state.update(
                status="downloading",
                percent=percent,
                title=title,
            )
        elif status == "finished":
            _download_state.update(percent=100.0, status="processing")


def _download_playlist(url: str, output_dir: Path) -> None:
    options: dict[str, Any] = {
        "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(),
        "outtmpl": str(output_dir / "%(playlist_index)03d - %(title).200B.%(ext)s"),
        "progress_hooks": [_update_progress],
        "noplaylist": False,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "windowsfilenames": True,
        "overwrites": False,
    }

    try:
        with YoutubeDL(options) as downloader:
            result = downloader.download([url])
        if result:
            raise RuntimeError(f"yt-dlp exited with status {result}.")
    except Exception as exc:
        with _state_lock:
            _download_state.update(status="error", error=str(exc))
        return

    with _state_lock:
        _download_state.update(status="complete", percent=100.0, title="", error="")


@app.get("/")
async def home() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.post("/api/download")
async def start_download(request: DownloadRequest) -> dict[str, str]:
    try:
        url = validate_playlist_url(request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    output_dir = (
        Path(request.output_dir).expanduser()
        if request.output_dir and request.output_dir.strip()
        else Path.home() / "Downloads" / "YtPlaylistDownloads"
    )
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        output_dir = output_dir.resolve()
    except OSError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot use the selected output folder: {exc}",
        ) from exc

    with _state_lock:
        if _download_state["status"] in {"queued", "downloading", "processing"}:
            raise HTTPException(status_code=409, detail="A download is already running.")
        _download_state.update(
            status="queued",
            percent=0.0,
            title="",
            error="",
            output_dir=str(output_dir),
        )

    worker = Thread(target=_download_playlist, args=(url, output_dir), daemon=True)
    worker.start()
    return {"message": "Playlist download started.", "output_dir": str(output_dir)}


@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    with _state_lock:
        return dict(_download_state)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
