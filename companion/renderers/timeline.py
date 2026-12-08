"""Normalize clips and assemble bounded, frame-exact timeline chunks."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from engine import layout_modes, option_range, probe

from .ffmpeg import (GRAPH_THREADS, INTERMEDIATE, VideoSource, frame_at, frame_bounds,
                     normalize_filters, render_command, seconds)


CHUNK_PIECES = 24


@dataclass
class Segment:
    clip: object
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


def normalize_clip(clip, index, request, root, source, mode):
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
    color = request.options.get("colorTreatment", "natural")
    grade = None if clip.transition_overlay else {
        "warm": "colorbalance=rs=.025:bs=-.025:rm=.025:bm=-.025:rh=.025:bh=-.025",
        "cool": "colorbalance=rs=-.025:bs=.025:rm=-.025:bm=.025:rh=-.025:bh=.025",
    }.get(color)
    # Retiming is already baked by prepare_creative_clips in the order pipeline.
    speed = float(request.playback_rates.get(index, 1.0))
    if speed <= 0:
        raise ValueError("Clip speed must be positive")
    span = clip.duration * speed
    seek = max(0.0, clip.source_start)
    # A legacy edit can request longer than the source. Keep its tail in place.
    if source.duration:
        seek = min(seek, max(0.0, source.duration - 1 / float(source.average_fps)))
    filters = normalize_filters(
        request.fps, width, height, end - start, crop_center, speed, mirrored,
        role == "three-pane" and request.options.get("selectionMode") == "face",
        face_expression(track, request.fps, mirrored), grade,
        speed < 1 and request.options.get("superSlowMotion", False),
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
                         f"setpts=PTS-STARTPTS,tpad=start_mode=clone:start={lead}:stop_mode=clone:stop={tail},"
                         f"fps={self.request.fps},trim=end_frame={count},settb=1/{self.request.fps},setpts=N")

    def black(self, count):
        r = self.request
        return self.node(f"color=c=black:s={r.width}x{r.height}:r={r.fps},trim=end_frame={count},setsar=1,setpts=N")

    def scene(self, segments, stamp, start, end):
        layers = [segment for segment in segments if segment.start <= stamp < segment.end]
        overlays = [s for s in layers if s.clip.transition_overlay]
        if overlays:
            return self.slice(overlays[-1], start, end)
        layers.sort(key=lambda s: (not s.clip.underlay, s.role == "full-screen", s.clip.pane))
        if len(layers) == 1 and layers[0].role == "full-screen" and layers[0].clip.expansion_from is None:
            return self.slice(layers[0], start, end)
        canvas = self.black(end - start)
        for layer in layers:
            image = self.slice(layer, start, end)
            canvas = self.node(f"{canvas}{image}overlay=x={layer.x}:y={layer.y}:shortest=1")
        return canvas

    def piece(self, segments, start, end, transition):
        if transition is None:
            return self.scene(segments, start, start, end)
        fps = self.request.fps
        cut = frame_at(transition["cut"], fps)
        outgoing = self.scene(segments, cut - 1, start, end)
        incoming = self.scene(segments, cut, start, end)
        family = transition["family"]
        effect = {"dissolve": "fade", "slideTransitions":
                  "slideup" if transition.get("direction", 1) > 0 else "slidedown"}[family]
        duration = seconds(end - start - 1, fps)
        a = self.node(f"{outgoing}format=yuv444p,fps={fps}")
        b = self.node(f"{incoming}format=yuv444p,fps={fps}")
        return self.node(f"{a}{b}xfade=transition={effect}:duration={duration}:offset=0,"
                         f"trim=end_frame={end-start},format=yuv420p,settb=1/{fps},setpts=N")

    def write(self, work, index, frames):
        names = "".join(self.outputs)
        label = self.node(f"{names}concat=n={len(self.outputs)}:v=1:a=0,settb=1/{self.request.fps},setpts=N")
        script = work / f"chunk-{index:05d}.txt"
        script.write_text(";\n".join(self.filters), encoding="utf-8")
        chunk = work / f"chunk-{index:05d}.nut"
        inputs = [arg for path in self.inputs for arg in ("-threads", "1", "-i", str(path))]
        render_command(["ffmpeg", "-y", "-nostdin", "-v", "error", *GRAPH_THREADS, *inputs,
                        "-filter_complex_script", str(script), "-map", label, "-frames:v", str(frames),
                        *INTERMEDIATE, str(chunk)], self.request)
        return chunk


def render_chunks(request, work, frames):
    mode = layout_modes(request.options)[0]
    sources = {}
    segments = []
    for index, clip in enumerate(request.clips):
        path = str(Path(clip.path).resolve())
        if path not in sources:
            sources[path] = VideoSource.from_probe(probe(path))
        segment = normalize_clip(clip, index, request, work, sources[path], mode)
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
