"""Real media fixtures for creative effects and pane layouts."""
from pathlib import Path
import threading

from creative_edit import direct, prepare_creative_clips, time_knots
from engine import Clip, probe, run
from transition_edit import prepare_transitions
from music_analysis import BeatGrid
from renderers.base import renderer_name
from smoke import render_fixture


def check_creative(root, progress=None):
    import numpy as np
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    cancel = threading.Event()
    sources = []
    for i in range(4):
        path = root / f"creative-source-{i}.mp4"
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=10",
             "-f", "lavfi", "-i", f"sine=frequency={220+i*100}:duration=10",
             "-vf", f"hue=h={i*50}", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(path)])
        sources.append(path)
    song = root / "creative-song.wav"
    run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=12", str(song)])
    beats = BeatGrid([i * .5 for i in range(25)], tempo=120,
                     strengths=[(i*.5, 1) for i in range(25)], energy=[(0, .9)])
    options = {"sourceAudio": "all", "style": "high-energy", "outputCodec": "h264",
               "transitionFamilies": ["cut"], "creativeManaged": True, "transitionsManaged": True, "effectIntensity": "bold"}
    results = []
    for role in ("full-screen", "grid", "three-pane"):
        panes = 1 if role == "full-screen" else 4 if role == "grid" else 3
        groups = 6 if role == "full-screen" else 2
        clips = [Clip((i + group) % 4 + 1, str(sources[(i + group) % 4]), .5, 2, group * 2,
                      i, None, True, layout_role=role) for group in range(groups) for i in range(panes)]
        clips, plans = direct(clips, beats, options)
        for i, plan in enumerate(plans):
            plan["dominant"] = ("beatPunch", "impactRecoil", "speedRamps", "motionEcho", "rgbSplit", "freezeAccents")[i % 6]
            plan["hits"] = [(.25, 1), (1.25, 1)]
            plan["bloom"] = True
            plan["look"] = ("anamorphicFlares", "lightRays", "outlineEcho", "swirlyBokeh", None, None)[i % 6]
            plan["knots"] = time_knots(2, plan["hits"], plan["cue"], options, plan["dominant"])
        prepare = prepare_creative_clips
        ffmpeg = renderer_name() == "ffmpeg"
        if ffmpeg:
            from renderers.effects import prepare_effects as prepare
        prepared = prepare(clips, plans, options, root / role, 30, cancel, progress or (lambda *_: None))
        overlays, transitions = prepare_transitions(prepared, beats, dict(options, layoutModes=[role]),
            root / role / "transitions", 640, 360, 30, cancel, progress or (lambda *_: None),
            native_families=("slideTransitions",) if ffmpeg else ())
        output = root / f"creative-{role}.mp4"
        render_fixture([*prepared, *overlays], str(song), output, 640, 360, 30, dict(options, layoutModes=[role]), cancel,
                       progress or (lambda *_: None), transitions)
        info = probe(output)
        expected = 12 if role == "full-screen" else 4
        if abs(float(info["format"]["duration"]) - expected) > .15:
            raise RuntimeError(f"Creative {role} duration was incorrect")
        raw, _ = run(["ffmpeg", "-v", "error", "-ss", "0.7", "-i", str(output), "-frames:v", "1",
                      "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
        frame = np.frombuffer(raw, np.uint8).reshape(360, 640, 3)
        cells = [frame] if role == "full-screen" else [frame[:, i*640//3:(i+1)*640//3] for i in range(3)] if role == "three-pane" else [frame[y:y+180, x:x+320] for y in (0,180) for x in (0,320)]
        if any(float(cell.mean()) < 10 or float(cell.std()) < 10 for cell in cells):
            raise RuntimeError(f"Creative {role} rendered an empty pane")
        # Verify the actual final render contains the overlay pixels at the cut.
        # A generated transition file existing on disk alone is not sufficient.
        for overlay in overlays:
            at = overlay.record_start + overlay.duration / 2
            final, _ = run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(output),
                "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
            expected_frame, _ = run(["ffmpeg", "-v", "error", "-ss", str(overlay.duration / 2), "-i", overlay.path,
                "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
            difference = float(np.abs(np.frombuffer(final, np.uint8).astype(float)
                                     - np.frombuffer(expected_frame, np.uint8)).mean())
            if difference > 22:
                raise RuntimeError(f"{role} transition did not survive the render (pixel difference {difference:.1f})")
        results.append({"name": f"creative-{role}", "output": str(output), "duration": expected,
                        "transitions": sum(not t.get("skipped") for t in transitions), "transitionFamilies": [t["family"] for t in transitions]})
    return results


if __name__ == "__main__":
    import argparse
    import json
    from tempfile import TemporaryDirectory

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work_dir", type=Path, nargs="?")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="pmv-creative-") as temp:
        reports = check_creative(args.work_dir or temp, lambda p, m: print(f"{p:.1f}% {m}", flush=True))
        print(json.dumps(reports, indent=2))
        print(f"Passed {len(reports)} creative render fixtures")
