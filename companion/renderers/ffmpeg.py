"""Frame-based FFmpeg rendering without Resolve."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import shlex
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from tempfile import mkdtemp

from engine import probe, run

from .base import Renderer


SOFTWARE = {
    "av1": ("libsvtav1", "av1", "6", "30"),
    "h264": ("libx264", "h264", "medium", "18"),
    "h265": ("libx265", "hevc", "medium", "20"),
}
GRAPH_THREADS = ["-filter_threads", "2", "-filter_complex_threads", "2"]
INTERMEDIATE = ["-an", "-c:v", "ffv1", "-threads", "2", "-pix_fmt", "yuv420p"]


@lru_cache(maxsize=1)
def ffmpeg_version():
    out, _ = run(["ffmpeg", "-version"])
    return out.decode(errors="replace").splitlines()[0]


@lru_cache(maxsize=1)
def installed_encoders():
    out, _ = run(["ffmpeg", "-hide_banner", "-encoders"])
    return frozenset(fields[1] for line in out.decode(errors="replace").splitlines()
                     if len(fields := line.split()) >= 2 and fields[0].startswith("V") and len(fields[0]) == 6)


def encoder_args(encoder, codec):
    if encoder.endswith("_nvenc"):
        return ["-c:v", encoder, "-preset", "p5", "-rc", "vbr", "-cq", "23", "-b:v", "0"]
    if encoder.endswith("_vaapi"):
        return ["-c:v", encoder, "-rc_mode", "CQP", "-qp", "23"]
    _, _, preset, quality = SOFTWARE[codec]
    if codec == "av1":
        preset = os.getenv("PMV_AV1_PRESET", preset)
        quality = os.getenv("PMV_AV1_CRF", quality)
        if not (preset.isdecimal() and 0 <= int(preset) <= 13 and quality.isdecimal() and 0 <= int(quality) <= 63):
            raise ValueError("PMV_AV1_PRESET must be 0–13 and PMV_AV1_CRF must be 0–63")
    args = ["-c:v", encoder, "-preset", preset, "-crf", quality]
    if codec == "av1":
        args += ["-svtav1-params", "lp=4"]
    elif codec == "h265":
        args += ["-x265-params", "pools=4:frame-threads=2"]
    return args


@lru_cache(maxsize=12)
def hardware_works(encoder, codec, device):
    command = ["ffmpeg", "-nostdin", "-v", "error", *GRAPH_THREADS]
    if encoder.endswith("_vaapi"):
        command += ["-vaapi_device", device]
    command += ["-f", "lavfi", "-i", "color=s=128x128:r=30", "-frames:v", "4"]
    if encoder.endswith("_vaapi"):
        command += ["-vf", "format=nv12,hwupload"]
    try:
        run([*command, *encoder_args(encoder, codec), "-f", "null", "-"], timeout=15)
    except (OSError, RuntimeError, TimeoutError):
        return False
    return True


def select_encoder(codec, encoders, hardware="off", device="/dev/dri/renderD128"):
    if codec not in SOFTWARE:
        raise ValueError("Choose H.264, H.265, or AV1 for MP4 rendering")
    if hardware not in ("off", "auto", "nvenc", "vaapi"):
        raise ValueError("PMV_HW_ENCODER must be off, auto, nvenc, or vaapi")
    preferred = {"off": (), "auto": ("nvenc", "vaapi"), "nvenc": ("nvenc",), "vaapi": ("vaapi",)}[hardware]
    for suffix in preferred:
        encoder = f"{SOFTWARE[codec][1]}_{suffix}"
        if encoder in encoders and hardware_works(encoder, codec, device):
            return encoder
    software = SOFTWARE[codec][0]
    if software in encoders:
        return software
    raise RuntimeError(f"No usable FFmpeg {codec.upper()} encoder. Install an FFmpeg build with {software}.")


def frame_at(seconds, fps):
    return round(round(seconds * fps, 9))


def frame_bounds(clip, fps):
    return frame_at(clip.record_start, fps), frame_at(clip.record_start + clip.duration, fps)


def seconds(frames, fps):
    return f"{frames / fps:.9f}"


def concat_path(path):
    value = str(Path(path).resolve())
    if "\r" in value or "\n" in value:
        raise ValueError("Newlines cannot be represented in an FFmpeg concat filename")
    return "'" + value.replace("'", "'\\''") + "'"


@dataclass(frozen=True)
class VideoSource:
    duration: float | None
    fps: Fraction
    average_fps: Fraction
    width: int
    height: int
    sar: Fraction
    rotation: float
    has_audio: bool

    @classmethod
    def from_probe(cls, info):
        streams = info.get("streams", [])
        video = next((stream for stream in streams if stream.get("codec_type") == "video"
                      and not stream.get("disposition", {}).get("attached_pic")), None)
        if video is None:
            raise ValueError("Selected source has no video stream")
        def ratio(value, default):
            try:
                return Fraction(value.replace(":", "/")) or default
            except (ValueError, ZeroDivisionError, AttributeError):
                return default
        avg = ratio(video.get("avg_frame_rate"), Fraction(30))
        rotation = next((side["rotation"] for side in video.get("side_data_list", []) if "rotation" in side),
                        video.get("tags", {}).get("rotate", 0))
        length = video.get("duration") or info.get("format", {}).get("duration")
        return cls(float(length) if length and length != "N/A" else None, ratio(video.get("r_frame_rate"), avg),
                   avg, int(video["width"]), int(video["height"]), ratio(video.get("sample_aspect_ratio"), Fraction(1)),
                   float(rotation), any(s["codec_type"] == "audio" for s in streams))


def normalize_filters(fps, width, height, count, crop_center=0.5, speed=1, mirrored=False,
                      full_height=False, crop_x=None, look=None, interpolate=False, zoom=1):
    """FFmpeg autorotates, then normalize display aspect and resample by timestamps."""
    filters = [f"setpts=(PTS-STARTPTS)/{speed:.10g}"]
    if interpolate:
        filters += ["fps=60", "tpad=stop_mode=clone:stop=4",
                    f"minterpolate=fps={fps}:mi_mode=mci:mc_mode=aobmc:vsbmc=1"]
    filters += [f"fps={fps}", "scale=w='max(2,trunc(iw*sar/2)*2)':h=ih", "setsar=1"]
    if mirrored:
        filters.append("hflip")
    if full_height:
        filters += [f"scale=-2:{height}", f"pad=w='max(iw,{width})':h=ih:x=(ow-iw)/2:y=0"]
    else:
        filters.append(f"scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2")
    if zoom > 1:
        filters.append(f"scale=w='ceil(iw*{zoom:.7f}/2)*2':h='ceil(ih*{zoom:.7f}/2)*2'")
    x = crop_x or f"clip(iw*{crop_center:.7f}-ow/2,0,iw-ow)"
    filters += [f"crop={width}:{height}:x='{x}':y=(ih-oh)/2", "setsar=1"]
    if look:
        filters.append(look)
    filters += ["format=yuv420p", f"tpad=stop_mode=clone:stop={count}", f"trim=end_frame={count}", "setpts=PTS-STARTPTS"]
    return ",".join(filters)


def final_command(list_path, audio, output, frames, fps, encoder, codec, device):
    command = ["ffmpeg", "-y", "-nostdin", "-v", "error", *GRAPH_THREADS]
    if encoder.endswith("_vaapi"):
        command += ["-vaapi_device", device]
    shape = f"settb=1/{fps},setpts=N"
    if encoder.endswith("_vaapi"):
        shape += ",format=nv12,hwupload"
    audio_length = seconds(frames, fps)
    # Pad the one prepared mix if needed, then fade its last 30ms.
    fade = max(0, frames / fps - .03)
    return [*command, "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-i", str(Path(audio).resolve()), "-map", "0:v:0", "-map", "1:a:0",
            "-vf", shape, "-af", f"aresample=48000,apad,atrim=duration={audio_length},afade=t=out:st={fade:.9f}:d=0.03,asetpts=N/SR/TB",
            "-r", str(fps), "-frames:v", str(frames), *encoder_args(encoder, codec),
            "-threads", "4", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(output)]


def encode_with_progress(command, request, frames):
    request.log(shlex.join(command))
    tail = deque(maxlen=40)
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          encoding="utf-8", errors="replace") as process:
        finished = threading.Event()

        def watch_cancel():
            while not finished.wait(.15):
                if request.cancel.is_set():
                    process.kill()
                    break

        def collect_errors():
            for line in process.stderr:
                tail.append(line.rstrip())

        readers = [threading.Thread(target=watch_cancel, daemon=True),
                   threading.Thread(target=collect_errors, daemon=True)]
        for reader in readers:
            reader.start()
        last = -1
        try:
            for line in process.stdout:
                key, _, value = line.strip().partition("=")
                if key == "frame" and value.isdecimal():
                    percent = min(99, 78 + 21 * int(value) / frames)
                    if percent > last:
                        request.progress(percent, f"Encoding MP4: frame {value}/{frames}")
                        last = percent
            result = process.wait()
        finally:
            finished.set()
            if process.poll() is None:
                process.kill()
            process.wait()
            for reader in readers:
                reader.join()
        if request.cancel.is_set():
            raise InterruptedError("FFmpeg render cancelled")
        if result:
            raise RuntimeError("FFmpeg encode failed: " + "\n".join(tail))


def render_command(command, request):
    request.log(shlex.join(command))
    run(command, cancel=request.cancel, log=False)


def validate_output(path, frames, width, height, fps, codec):
    info = probe(path)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    if (not video or (video["width"], video["height"]) != (width, height)
            or Fraction(video["avg_frame_rate"]) != fps or video["codec_name"] != SOFTWARE[codec][1]
            or int(video.get("nb_frames") or 0) != frames):
        raise RuntimeError(f"Unexpected rendered video stream: {video}")
    if len(audio) != 1 or audio[0]["codec_name"] != "aac":
        raise RuntimeError("Rendered MP4 must contain one AAC audio stream")
    audio_start = float(audio[0].get("start_time", 0))
    video_start = float(video.get("start_time", 0))
    if (abs(audio_start - video_start) > 1 / fps
            or abs(audio_start + float(audio[0]["duration"]) - video_start - frames / fps) > 1 / fps):
        raise RuntimeError("Rendered audio and video differ by more than one frame")
    return info


def validation_path():
    root = Path(os.environ.get("PMV_STATE_DIR") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "cove-pmv-maker")
    return root / "validated-ffmpeg.json"


class FfmpegRenderer(Renderer):
    name = "ffmpeg"

    def check_codec(self, codec):
        return select_encoder(codec, installed_encoders(), os.getenv("PMV_HW_ENCODER", "off"),
                              os.getenv("PMV_VAAPI_DEVICE", "/dev/dri/renderD128"))

    def health(self):
        version = ffmpeg_version()
        try:
            marker = json.loads(validation_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        encoders, unavailable = {}, {}
        for codec in SOFTWARE:
            try:
                encoders[codec] = self.check_codec(codec)
            except RuntimeError as exc:
                unavailable[codec] = str(exc)
        return {"ok": bool(encoders), "error": None if encoders else "No supported FFmpeg encoders are available",
                "renderer": self.name, "supportsDrp": False, "supportsShotcut": True,
                "supportsFolderPicker": False, "product": "FFmpeg", "version": version,
                "encoders": encoders, "availableEncoders": sorted(installed_encoders()),
                "unavailableCodecs": unavailable, "validated": marker.get("version") == version and marker.get("schema") == 1}

    def render(self, request):
        request.work_dir.mkdir(parents=True, exist_ok=True)
        work = Path(mkdtemp(prefix="ffmpeg-", dir=request.work_dir))
        keep = False
        try:
            return self._render(request, work)
        except Exception as exc:
            keep = os.getenv("PMV_KEEP_TEMP") == "1" and not isinstance(exc, InterruptedError)
            if keep:
                request.log(f"Kept FFmpeg intermediates at {work}")
            raise
        finally:
            if not keep:
                shutil.rmtree(work, ignore_errors=True)

    def _render(self, request, work):
        from .timeline import render_chunks
        if not request.clips:
            raise ValueError("Cannot render an empty edit")
        duration = request.duration
        if duration is None:
            duration = max(clip.record_start + clip.duration for clip in request.clips)
        frames = frame_at(duration, request.fps)
        if frames <= 0:
            raise ValueError("The edit must contain at least one frame")
        codec = request.options.get("outputCodec", "av1")
        encoder = self.check_codec(codec)
        version = ffmpeg_version()
        request.progress(53, f"Normalizing clips for FFmpeg ({encoder})")
        chunks = render_chunks(request, work, frames)
        listing = work / "chunks.ffconcat"
        listing.write_text("ffconcat version 1.0\n" + "".join(
            f"file {concat_path(path)}\nduration {seconds(count, request.fps)}\n" for path, count in chunks), encoding="utf-8")
        output = Path(request.output_path).resolve()
        partial = work / "encoding.mp4"
        device = os.getenv("PMV_VAAPI_DEVICE", "/dev/dri/renderD128")
        encode_with_progress(final_command(listing, request.audio_path, partial, frames, request.fps, encoder, codec, device),
                             request, frames)
        validate_output(partial, frames, request.width, request.height, request.fps, codec)
        # Work and output directories can be on different filesystems.
        staging = output.with_name(f".pmv-{secrets.token_hex(8)}.mp4")
        with staging.open("xb") as target:
            try:
                with partial.open("rb") as source:
                    shutil.copyfileobj(source, target)
                target.close()
                staging.replace(output)
            finally:
                staging.unlink(missing_ok=True)
        return {"renderer": self.name, "ffmpegVersion": version, "encoder": encoder,
                "width": request.width, "height": request.height, "fps": request.fps, "frameCount": frames}
