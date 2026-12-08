"""Normalize clips and assemble bounded, frame-exact timeline chunks."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

from engine import Clip, filter_complex_file, layout_modes, option_range, probe, run

from .ffmpeg import (GRAPH_THREADS, INTERMEDIATE, VideoSource, frame_at, frame_bounds,
                     normalize_filters, render_command, seconds)


CHUNK_PIECES = 24


@dataclass
class Segment:
    clip: Clip
    path: Path
    start: int
    end: int
    role: str
    x: int
    y: int
    width: int
    height: int


def tile_bounds(role, pane, width, height):
    if role == "three-pane":
        cols, rows = 3, 1
    elif role == "grid":
        cols, rows = 2, 2
    else:
        return 0, 0, width, height
    col, row = pane % cols, pane // cols
    left, right = (2 * round(n * width / cols / 2) for n in (col, col + 1))
    top, bottom = (2 * round(n * height / rows / 2) for n in (row, row + 1))
    return left, top, right - left, bottom - top


def face_expression(track, fps, mirrored):
    if not track:
        return None
    points = [(max(0, frame_at(at, fps)), 1 - center if mirrored else center) for at, center in track]
    # Match Resolve's crop changes at the midpoint between measured face positions.
    expression = f"{points[-1][1]:.7f}"
    for (first, center), (second, _) in reversed(list(zip(points, points[1:]))):
        expression = f"if(lt(n,{(first + second) / 2:g}),{center:.7f},{expression})"
    return f"clip(iw*({expression})-ow/2,0,iw-ow)"


def sample_luma(path, cancel):
    try:
        _, log = run(["ffmpeg", "-nostdin", "-hide_banner", *GRAPH_THREADS, "-i", path, "-t", "2",
                      "-vf", "fps=1,scale=64:-2,signalstats,metadata=print:key=lavfi.signalstats.YAVG",
                      "-an", "-f", "null", "-"], cancel=cancel, timeout=30)
    except (RuntimeError, TimeoutError):
        return 112
    values = [float(item) for item in re.findall(rb"lavfi\.signalstats\.YAVG=([0-9.]+)", log)]
    return sum(values) / len(values) if values else 112


def clip_look(clip, options, luma):
    if clip.transition_overlay:
        return None
    treatment = options.get("colorTreatment", "natural")
    brightness = max(.82, min(1.18, 112 / max(30, luma))) if treatment == "matched" else 1
    slopes = {"warm": (1.04, 1, .96), "cool": (.96, 1, 1.04)}.get(treatment, (1, 1, 1))
    look = []
    if treatment != "natural":
        channels = ":".join(f"{channel}='clip(val*{slope * brightness:.5f},0,maxval)'"
                            for channel, slope in zip("rgb", slopes))
        look.append(f"lutrgb={channels}")
    if not options.get("creativeManaged") and clip.accent:
        phase = (clip.record_start * .381966 + clip.pane * .217) % 1
        flash = option_range(options, "flashIntensity", phase, 0)
        glitch = option_range(options, "glitchIntensity", phase, 0)
        if flash > 0:
            look.append(f"eq=brightness={flash * .18:.6f}:enable='lt(t,.12)'")
        if glitch > 0:
            look.append(f"chromashift=cbh={max(1, round(12 * glitch))}:crh={-max(1, round(12 * glitch))}:enable='lt(t,.12)'")
    return ",".join(look) or None


def normalize_clip(clip, index, request, root, source, mode, luma):
    start, end = frame_bounds(clip, request.fps)
    if end <= start:
        return None
    role = clip.layout_role or mode
    x, y, width, height = tile_bounds(role, clip.pane, request.width, request.height)
    target = root / f"segment-{index:06d}.nut"
    crop_center = .5 if role == "full-screen" else clip.crop_center
    mirrored = clip.mirrored and role != "full-screen"
    if mirrored:
        crop_center = 1 - crop_center
    track = clip.face_track if role == "three-pane" else ()
    grade = clip_look(clip, request.options, luma)
    # Retiming is already baked by prepare_creative_clips in the order pipeline.
    speed = float(request.playback_rates.get(index, 1.0))
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("Clip speed must be positive")
    span = clip.duration * speed
    seek = max(0.0, clip.source_start)
    # A legacy edit can request longer than the source. Keep its tail in place.
    if source.duration:
        seek = min(seek, max(0.0, source.duration - 1 / float(source.average_fps)))
    zoom = 1.0
    if not request.options.get("creativeManaged") and not clip.transition_overlay and not track:
        style = request.options.get("style")
        if style == "cinematic" or (style == "high-energy" and clip.accent):
            phase = (clip.record_start * .381966 + clip.pane * .217) % 1
            zoom += (.03 if style == "cinematic" else .1) * option_range(request.options, "motionIntensity", phase, .25)
    filters = normalize_filters(
        request.fps, width, height, end - start, crop_center, speed, mirrored,
        role == "three-pane" and request.options.get("selectionMode") == "face",
        face_expression(track, request.fps, mirrored), grade,
        speed < 1 and request.options.get("superSlowMotion", False), zoom,
    )
    filters = f"trim=duration={span:.9f}," + filters
    render_command(["ffmpeg", "-y", "-nostdin", "-v", "error", *GRAPH_THREADS,
                    "-ss", f"{seek:.9f}", "-threads", "2", "-i", str(Path(clip.path).resolve()),
                    "-map", "0:V:0", "-vf", filters, "-frames:v", str(end - start),
                    *INTERMEDIATE, str(target)], request)
    return Segment(clip, target, start, end, role, x, y, width, height)


def dissolve_transitions(clips, options, fps, existing=()):
    """Fill unused cut windows with short, centered dissolves."""
    occupied = [(p["startFrame"], p["startFrame"] + p["frames"])
                for p in existing if not p.get("skipped")]
    main = [c for c in clips if not c.transition_overlay and not c.underlay]
    ending, starting = {}, {}
    for clip in main:
        start, end = frame_bounds(clip, fps)
        starting.setdefault(start, []).append(clip)
        ending.setdefault(end, []).append(clip)
    result = []
    for cut in sorted(starting.keys() & ending.keys()):
        adjacent = starting[cut] + ending[cut]
        if any(c.expansion_from is not None for c in adjacent):
            continue
        intensity = option_range(options, "transitionIntensity", (cut / fps * .381966) % 1, .25)
        count = round(min(.5 * intensity, min(c.duration for c in adjacent) / 2) * fps)
        if count < 2:
            continue
        start = cut - count // 2
        if start < 0 or any(start < end and start + count > begin for begin, end in occupied):
            continue
        occupied.append((start, start + count))
        result.append({"family": "dissolve", "cut": cut / fps, "startFrame": start,
                       "frames": count, "native": True})
    return result


def timeline_pieces(segments, frames, transitions=()):
    """Keep each transition intact, including when a chunk ends nearby."""
    edges = {0, frames}
    for segment in segments:
        edges.update((max(0, min(frames, segment.start)), max(0, min(frames, segment.end))))
    native = {}
    for trans in sorted(transitions, key=lambda row: row["startFrame"]):
        if not trans.get("native") or trans.get("skipped"):
            continue
        start = trans["startFrame"]
        end = start + trans["frames"]
        if start < 0 or end > frames or end - start < 2:
            continue
        if native and start < max(row[0] for row in native.values()):
            raise ValueError("Overlapping native transition windows")
        native[start] = end, trans
        edges.update((start, end))
    ordered = sorted(edges)
    pieces = []
    index = 0
    while index < len(ordered) - 1:
        start = ordered[index]
        if start in native:
            end, trans = native[start]
            pieces.append((start, end, trans))
            while ordered[index] < end:
                index += 1
        else:
            pieces.append((start, ordered[index + 1], None))
            index += 1
    return pieces


class ChunkGraph:
    def __init__(self, request):
        self.request = request
        self.inputs = []
        self.filters = []

    def node(self, expression):
        name = f"n{len(self.filters)}"
        self.filters.append(f"{expression}[{name}]")
        return f"[{name}]"

    def slice(self, segment, start, end):
        count = end - start
        # Freeze the nearest chosen frame when a centered transition asks for
        # a handle beyond the edit. The chosen source range is never expanded.
        first = min(max(start, segment.start), segment.end - 1)
        last = max(first + 1, min(end, segment.end))
        lead = min(count - 1, max(0, first - start))
        if end <= segment.start:
            lead = count - 1
        tail = max(0, count - (last - first) - lead)
        index = len(self.inputs)
        self.inputs.append(segment.path)
        return self.node(f"[{index}:v]trim=start_frame={first - segment.start}:end_frame={last - segment.start},"
                         f"setpts=PTS-STARTPTS,fps={self.request.fps}:eof_action=pass,tpad=start_mode=clone:start={lead}:stop_mode=clone:stop={tail},"
                         f"trim=end_frame={count},settb=1/{self.request.fps},setpts=N")

    def black(self, count):
        r = self.request
        return self.node(f"color=c=black:s={r.width}x{r.height}:r={r.fps},trim=end_frame={count},setsar=1,setpts=N")

    def expansion(self, canvas, image, layer, start):
        r = self.request
        clip = layer.clip
        offset = start - layer.start
        duration = max(1, frame_at(clip.expansion_duration, r.fps) - 1)
        role = clip.expansion_layout or "three-pane"
        x, y, width, height = tile_bounds(role, clip.expansion_from, r.width, r.height)

        def eased(expr):
            phase = f"clip(({expr}+{offset})/{duration},0,1)"
            return f"({phase}*{phase}*(3-2*{phase}))"

        if role == "grid":
            progress = eased("n")
            scaled = self.node(f"{image}scale=w='2*trunc(({width}+({r.width}-{width})*{progress})/2)':"
                               f"h='2*trunc(({height}+({r.height}-{height})*{progress})/2)':eval=frame,setsar=1")
            placement = eased("n-1")
            return self.node(f"{canvas}{scaled}overlay=x='{x}*(1-{placement})':y='{y}*(1-{placement})':shortest=1")
        progress = eased("N")
        left = f"{x}*(1-{progress})"
        right = f"{x+width}+({r.width-x-width})*{progress}"
        mask = f"if(between(X,{left},{right}),255,0)"
        masked = self.node(f"{image}format=yuva420p,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='{mask}'")
        return self.node(f"{canvas}{masked}overlay=shortest=1")

    def scene(self, segments, stamp, start, end):
        layers = [segment for segment in segments if segment.start <= stamp < segment.end]
        overlays = [s for s in layers if s.clip.transition_overlay]
        if overlays:
            return self.slice(overlays[-1], start, end)
        layers.sort(key=lambda s: (not s.clip.underlay, s.role == "full-screen", s.clip.pane))
        if layers and layers[-1].role == "full-screen":
            top = layers[-1]
            expansion_frames = frame_at(top.clip.expansion_duration, self.request.fps)
            if top.clip.expansion_from is None or start >= top.start + expansion_frames:
                return self.slice(top, start, end)
        if layers and all(layer.role == layers[0].role for layer in layers):
            count = {"grid": 4, "three-pane": 3}.get(layers[0].role, 0)
            if count and {layer.clip.pane for layer in layers} == set(range(count)) and len(layers) == count:
                inputs = "".join(self.slice(layer, start, end) for layer in layers)
                layout = "|".join(f"{layer.x}_{layer.y}" for layer in layers)
                return self.node(f"{inputs}xstack=inputs={count}:layout={layout}:shortest=1")
        canvas = self.black(end - start)
        for layer in layers:
            image = self.slice(layer, start, end)
            if layer.clip.expansion_from is not None:
                canvas = self.expansion(canvas, image, layer, start)
            else:
                canvas = self.node(f"{canvas}{image}overlay=x={layer.x}:y={layer.y}:shortest=1")
        return canvas

    def piece(self, segments, start, end, transition):
        fps = self.request.fps
        if transition is None:
            image = self.scene(segments, start, start, end)
        else:
            cut = frame_at(transition["cut"], fps)
            outgoing = self.scene(segments, cut - 1, start, end)
            incoming = self.scene(segments, cut, start, end)
            family = transition["family"]
            effect = {"dissolve": "fade", "slideTransitions":
                      "slideup" if transition.get("direction", 1) > 0 else "slidedown"}[family]
            duration = seconds(end - start - 1, fps)
            a = self.node(f"{outgoing}format=yuv444p,fps={fps}:eof_action=pass")
            b = self.node(f"{incoming}format=yuv444p,fps={fps}:eof_action=pass")
            image = self.node(f"{a}{b}xfade=transition={effect}:duration={duration}:offset=0,format=yuv420p")
        # Framesync can shorten an interval at the last input EOF. Keep that
        # correction local so subsequent beat boundaries never move.
        count = end - start
        return self.node(f"{image}fps={fps}:eof_action=pass,tpad=stop_mode=clone:stop={count},"
                         f"trim=end_frame={count},settb=1/{fps},setpts=N")

    def write(self, work, index, frames):
        names = "".join(self.outputs)
        label = self.node(f"{names}concat=n={len(self.outputs)}:v=1:a=0,settb=1/{self.request.fps},setpts=N")
        script = work / f"chunk-{index:05d}.txt"
        script.write_text(";\n".join(self.filters), encoding="utf-8")
        chunk = work / f"chunk-{index:05d}.nut"
        inputs = [arg for path in self.inputs for arg in ("-threads", "1", "-i", str(path))]
        render_command(["ffmpeg", "-y", "-nostdin", "-v", "error", *GRAPH_THREADS, *inputs,
                        *filter_complex_file(script), "-map", label, "-frames:v", str(frames),
                        "-r", str(self.request.fps),
                        *INTERMEDIATE, str(chunk)], self.request)
        return chunk


def render_chunks(request, work, frames):
    mode = layout_modes(request.options)[0]
    sources, luma = {}, {}
    segments = []
    for index, clip in enumerate(request.clips):
        path = str(Path(clip.path).resolve())
        if path not in sources:
            sources[path] = VideoSource.from_probe(probe(path, cancel=request.cancel))
            if request.options.get("colorTreatment") == "matched" and not clip.transition_overlay:
                luma[path] = sample_luma(path, request.cancel)
        segment = normalize_clip(clip, index, request, work, sources[path], mode, luma.get(path, 112))
        if segment:
            segments.append(segment)
        request.progress(54 + 14 * (index + 1) / len(request.clips),
                         f"Normalized clip {index + 1}/{len(request.clips)}")
    transitions = request.transitions
    if not request.options.get("transitionsManaged") and "dissolve" in (request.options.get("transitionFamilies") or []):
        transitions = [*transitions, *dissolve_transitions(request.clips, request.options, request.fps, transitions)]
    pieces = timeline_pieces(segments, frames, transitions)
    chunks = []
    for offset in range(0, len(pieces), CHUNK_PIECES):
        group = pieces[offset:offset + CHUNK_PIECES]
        graph = ChunkGraph(request)
        graph.outputs = [graph.piece(segments, start, end, transition) for start, end, transition in group]
        count = group[-1][1] - group[0][0]
        chunks.append((graph.write(work, len(chunks), count), count))
        request.progress(68 + 10 * min(len(pieces), offset + len(group)) / len(pieces),
                         f"Assembled {offset + len(group)}/{len(pieces)} timeline sections")
    return chunks
