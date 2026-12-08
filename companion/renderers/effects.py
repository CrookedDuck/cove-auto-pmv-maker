"""Feed the existing OpenCV effect pass bounded, CFR, square-pixel inputs."""
from dataclasses import replace
from math import ceil
from pathlib import Path

from creative_edit import prepare_creative_clips
from engine import probe, run

from .ffmpeg import GRAPH_THREADS, VideoSource


def normalize_effect_inputs(clips, folder, cancel):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    inputs, prepared, sources = [], {}, {}
    for clip in clips:
        path = str(Path(clip.path).resolve())
        key = (path, clip.source_start, clip.duration)
        if key not in prepared:
            if path not in sources:
                sources[path] = VideoSource.from_probe(probe(path, cancel=cancel))
            source = sources[path]
            fps = min(120, max(1, round(float(source.average_fps))))
            count = max(1, ceil(clip.duration * fps))
            target = folder / f"effect-input-{len(prepared):05d}.mp4"
            filters = (f"trim=duration={clip.duration:.9f},setpts=PTS-STARTPTS,fps={fps},"
                       "scale=w='max(2,trunc(iw*sar/2)*2)':h='max(2,trunc(ih/2)*2)',"
                       f"setsar=1,tpad=stop_mode=clone:stop={count},trim=end_frame={count}")
            seek = clip.source_start
            if source.duration:
                seek = min(seek, max(0, source.duration - 1 / float(source.average_fps)))
            run(["ffmpeg", "-y", "-nostdin", "-v", "error", *GRAPH_THREADS, "-ss", f"{seek:.9f}",
                 "-threads", "2", "-i", path, "-map", "0:V:0", "-vf", filters, "-an", "-frames:v", str(count),
                 "-threads", "2", "-c:v", "libx264", "-crf", "10", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", str(target)], cancel=cancel)
            prepared[key] = str(target)
        inputs.append(replace(clip, path=prepared[key], source_start=0))
    return inputs


def prepare_effects(clips, plans, options, folder, fps, cancel, progress):
    if not plans:
        return clips
    inputs = normalize_effect_inputs(clips, Path(folder) / "inputs", cancel)
    return prepare_creative_clips(inputs, plans, options, Path(folder) / "rendered", fps, cancel, progress,
                                  original_clips=clips)
