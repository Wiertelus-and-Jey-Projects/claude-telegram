"""Pick the Telegram send method for a file and gather its metadata with ffprobe/ffmpeg.

Everything here is best effort: if ffprobe fails or takes too long the file is sent as a plain document.
Temp files (cover art, thumbnails) go into a caller-supplied directory that the caller cleans up.
"""
import asyncio
import json
import logging
import os
from dataclasses import dataclass, field as dc_field

log = logging.getLogger("media")

PROBE_TIMEOUT = 15
THUMB_TIMEOUT = 20
THUMB_MAX_BYTES = 200 * 1024
PHOTO_MAX_BYTES = 10 << 20
AUDIO_EXT = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".alac", ".wma", ".aiff", ".aif"}
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_CODECS = {"h264", "hevc", "vp8", "vp9", "av1", "mpeg4"}  # what Telegram clients can play inline


@dataclass
class Plan:
    method: str = "sendDocument"
    field: str = "document"
    params: dict = dc_field(default_factory=dict)
    thumb: str | None = None


async def _run(*cmd: str, timeout: float) -> bytes | None:
    """Run a command, return stdout or None on failure/timeout (process is killed and reaped)."""
    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError as e:
        log.debug("%s: %s", cmd[0], e)
        return None
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        log.warning("%s timed out after %ss", cmd[0], timeout)
        return None
    except asyncio.CancelledError:
        p.kill()
        await p.wait()
        raise
    return out if p.returncode == 0 else None


async def probe(path: str) -> dict | None:
    out = await _run("ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "--", path,
                     timeout=PROBE_TIMEOUT)
    try:
        return json.loads(out) if out else None
    except ValueError:
        return None


def _tags(info: dict) -> dict[str, str]:
    """All tags, lower-cased keys; container tags win over stream tags."""
    t: dict[str, str] = {}
    for src in [s.get("tags") or {} for s in info.get("streams", [])] + [(info.get("format") or {}).get("tags") or {}]:
        t.update({str(k).lower(): str(v).strip() for k, v in src.items() if str(v).strip()})
    return t


def _duration(info: dict) -> int | None:
    try:
        d = float((info.get("format") or {}).get("duration"))
        return max(1, round(d)) if d > 0 else None
    except (TypeError, ValueError):
        return None


def _dims(stream: dict) -> tuple[int, int] | None:
    w, h = stream.get("width"), stream.get("height")
    if not (isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0):
        return None
    rot = stream.get("tags", {}).get("rotate")
    for sd in stream.get("side_data_list", []) or []:
        rot = sd.get("rotation", rot)
    try:
        if rot is not None and abs(int(float(rot))) % 180 == 90:
            w, h = h, w
    except ValueError:
        pass
    return w, h


async def make_thumb(src: str, out: str, *pre: str, vmap: str = "0:v:0") -> str | None:
    """JPEG thumbnail <=320x320 and <200 KB from an image/video frame; tries smaller/lower quality until it fits."""
    for side, q in ((320, 4), (320, 9), (256, 14), (160, 18), (128, 24)):
        vf = f"scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease:flags=lanczos,format=yuvj420p"
        r = await _run("ffmpeg", "-v", "error", "-y", *pre, "-i", src, "-map", vmap, "-frames:v", "1", "-an", "-sn",
                       "-vf", vf, "-q:v", str(q), "-f", "mjpeg", out, timeout=THUMB_TIMEOUT)
        if r is not None and os.path.isfile(out) and 0 < os.path.getsize(out) <= THUMB_MAX_BYTES:
            return out
    if os.path.exists(out):
        os.unlink(out)
    return None


def _kind(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in AUDIO_EXT:
        return "audio"
    if ext in VIDEO_EXT:
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    if ext == ".gif":
        return "gif"
    return "other"


async def plan(path: str, tmp: str) -> Plan:
    """Decide how to send `path`; never raises (falls back to a plain document)."""
    try:
        kind = _kind(path)
        if kind == "other":
            return Plan()
        info = await probe(path)
        if not info:
            return Plan()
        streams = info.get("streams", [])
        size = os.path.getsize(path)
        vids = [s for s in streams if s.get("codec_type") == "video"]
        if kind == "audio":
            if not any(s.get("codec_type") == "audio" for s in streams):
                return Plan()
            tags = _tags(info)
            params = {"title": tags.get("title") or os.path.splitext(os.path.basename(path))[0][:200]}
            if performer := tags.get("artist") or tags.get("album_artist") or tags.get("albumartist"):
                params["performer"] = performer[:200]
            if d := _duration(info):
                params["duration"] = d
            thumb = None
            for s in vids:  # embedded cover art: attached_pic video stream
                if (s.get("disposition") or {}).get("attached_pic"):
                    thumb = await make_thumb(path, os.path.join(tmp, "cover.jpg"), vmap=f"0:{s['index']}")
                    break
            return Plan("sendAudio", "audio", params, thumb)
        if kind == "video":
            real = [s for s in vids if not (s.get("disposition") or {}).get("attached_pic")]
            if not real or real[0].get("codec_name") not in VIDEO_CODECS:
                return Plan()
            v = real[0]
            dims = _dims(v)
            params = {"supports_streaming": "true"}
            if dims:
                params["width"], params["height"] = dims
            dur = _duration(info)
            if dur:
                params["duration"] = dur
            at = "0" if not dur or dur < 3 else str(min(dur / 10, 10))
            thumb = await make_thumb(path, os.path.join(tmp, "thumb.jpg"), "-ss", at, vmap=f"0:{v['index']}")
            if not thumb and at != "0":
                thumb = await make_thumb(path, os.path.join(tmp, "thumb.jpg"), vmap=f"0:{v['index']}")
            return Plan("sendVideo", "video", params, thumb)
        if not vids or not (dims := _dims(vids[0])):
            return Plan()
        w, h = dims
        if kind == "gif":
            params = {"width": w, "height": h}
            if d := _duration(info):
                params["duration"] = d
            return Plan("sendAnimation", "animation", params)
        if size < PHOTO_MAX_BYTES and w + h <= 10000 and max(w, h) <= 20 * min(w, h) and len(vids) == 1 and \
                not (vids[0].get("avg_frame_rate") not in (None, "0/0") and vids[0].get("nb_frames", "1") not in ("1", "N/A")):
            return Plan("sendPhoto", "photo")
        return Plan()
    except Exception as e:  # metadata is optional, never block the upload
        log.warning("media plan failed for %s: %s", os.path.basename(path), e)
        return Plan()


def split_caption(arg: str) -> tuple[str, str]:
    """'[[SEND_FILE:/path | caption]]' argument -> (path, caption). Only the first ' | ' (pipe with whitespace
    on both sides) separates them, so the path is always the text before it and the caption never becomes a path."""
    path, sep, cap = arg.partition(" | ")
    cap = "".join(c for c in cap if c == "\n" or c >= " ").strip() if sep else ""
    return path.strip(), cap[:1024]
