"""Split a rendered MP4 into editable Shotcut cuts, with or without a PMV receipt."""
from __future__ import annotations

import argparse
import json
import re
from fractions import Fraction
from pathlib import Path
from xml.etree import ElementTree as ET

from engine import probe, run


def receipt_cuts(receipt, fps, frames):
    return sorted({0, frames, *(round(float(clip["record_start"]) * fps)
                               for clip in receipt["clips"]
                               if not clip.get("underlay") and 0 < round(float(clip["record_start"]) * fps) < frames)})


def detected_cuts(video, fps, frames, threshold):
    _, log = run(["ffmpeg", "-nostdin", "-hide_banner", "-i", str(video), "-map", "0:V:0",
                  "-vf", f"scale=320:-2,select='gt(scene,{threshold:.6f})',showinfo", "-an", "-f", "null", "-"])
    cuts = {0, frames}
    for match in re.findall(rb"pts_time:([0-9.eE+-]+)", log):
        frame = round(float(match) * fps)
        if 0 < frame < frames:
            cuts.add(frame)
    return sorted(cuts)


def property_(element, name, value):
    ET.SubElement(element, "property", name=name).text = str(value)


def make_project(video, profile, cuts, has_audio):
    frames = cuts[-1]
    end = str(frames - 1)
    root = ET.Element("mlt", producer="tractor", title="Shotcut")
    ET.SubElement(root, "profile", profile)

    black = ET.SubElement(root, "producer", id="black", out=end)
    property_(black, "resource", "0")
    property_(black, "mlt_service", "color")
    property_(black, "mlt_image_format", "rgba")
    background = ET.SubElement(root, "playlist", id="background")
    ET.SubElement(background, "entry", {"producer": "black", "in": "0", "out": end})
    main_bin = ET.SubElement(root, "playlist", id="main_bin")
    property_(main_bin, "xml_retain", 1)

    for name in (("audio", "video") if has_audio else ("video",)):
        chain = ET.SubElement(root, "chain", id=f"{name}_source", out=end)
        property_(chain, "resource", video)
        property_(chain, "mlt_service", "avformat")
        property_(chain, "length", frames)
        property_(chain, "eof", "pause")
        property_(chain, "shotcut:caption", Path(video).name)
        muted = "video" if name == "audio" else "audio"
        property_(chain, f"{muted}_index", -1)
        property_(chain, f"set.test_{muted}", 1)
        playlist = ET.SubElement(root, "playlist", id=name)
        property_(playlist, "shotcut:name", "A1" if name == "audio" else "V1")
        property_(playlist, f"shotcut:{name}", 1)
        ranges = [(0, frames)] if name == "audio" else zip(cuts, cuts[1:])
        for start, stop in ranges:
            ET.SubElement(playlist, "entry", {"producer": f"{name}_source", "in": str(start), "out": str(stop - 1)})

    tractor = ET.SubElement(root, "tractor", id="tractor", shotcut="1", out=end)
    property_(tractor, "shotcut", 1)
    ET.SubElement(tractor, "track", producer="background")
    if has_audio:
        ET.SubElement(tractor, "track", producer="audio", hide="video")
    ET.SubElement(tractor, "track", producer="video", hide="audio")
    if has_audio:
        mix = ET.SubElement(tractor, "transition", out=end)
        for key, value in {"a_track": 0, "b_track": 1, "mlt_service": "mix", "always_active": 1, "sum": 1}.items():
            property_(mix, key, value)
    blend = ET.SubElement(tractor, "transition", out=end)
    for key, value in {"a_track": 0, "b_track": 2 if has_audio else 1, "mlt_service": "frei0r.cairoblend",
                       "disable": 1}.items():
        property_(blend, key, value)
    return ET.ElementTree(root)


def export_shotcut(video, project, *, receipt=None, threshold=.32):
    video, project = Path(video).resolve(), Path(project).resolve()
    if project.suffix.lower() != ".mlt":
        raise ValueError("Shotcut project output must use the .mlt extension")
    if not 0 < threshold <= 1:
        raise ValueError("Scene detection threshold must be between 0 and 1")
    info = probe(video)
    streams = info.get("streams", [])
    stream = next((s for s in streams if s["codec_type"] == "video"
                   and not s.get("disposition", {}).get("attached_pic")), None)
    if stream is None:
        raise ValueError("The input has no video stream")
    fps = Fraction(stream["avg_frame_rate"])
    if fps <= 0:
        raise ValueError("The video does not have a usable frame rate")
    frames = int(stream.get("nb_frames") or round(float(stream.get("duration") or info["format"]["duration"]) * fps))
    if frames < 1:
        raise ValueError("The input video has no frames")
    if receipt is None:
        adjacent = video.with_suffix(".settings.json")
        if adjacent.is_file():
            receipt = json.loads(adjacent.read_text(encoding="utf-8"))
    cuts = receipt_cuts(receipt, fps, frames) if receipt is not None else detected_cuts(video, fps, frames, threshold)
    sar = Fraction((stream.get("sample_aspect_ratio") or "1:1").replace(":", "/"))
    width, height = stream["width"], stream["height"]
    display = Fraction(width, height) * sar
    profile = {"description": "PMV video", "width": str(width), "height": str(height), "progressive": "1",
               "frame_rate_num": str(fps.numerator), "frame_rate_den": str(fps.denominator),
               "sample_aspect_num": str(sar.numerator), "sample_aspect_den": str(sar.denominator),
               "display_aspect_num": str(display.numerator), "display_aspect_den": str(display.denominator),
               "colorspace": "709"}
    # A relative path keeps the MP4 and project portable when they move together.
    resource = video.name if video.parent == project.parent else str(video)
    tree = make_project(resource, profile, cuts, any(s["codec_type"] == "audio" for s in streams))
    ET.indent(tree, space="  ")
    with project.open("xb") as file:
        try:
            tree.write(file, encoding="utf-8", xml_declaration=True)
        except Exception:
            file.close()
            project.unlink(missing_ok=True)
            raise
    return len(cuts) - 1


def export_edl(project, output):
    """Write a non-drop-frame CMX3600 cut list from a generated MLT project."""
    root = ET.parse(project).getroot()
    profile = root.find("./profile")
    fps = round(Fraction(int(profile.attrib["frame_rate_num"]), int(profile.attrib["frame_rate_den"])))
    resource = root.findtext("./chain[@id='video_source']/property[@name='resource']")
    entries = root.findall("./playlist[@id='video']/entry")
    if len(entries) > 999:
        raise ValueError("CMX3600 supports up to 999 cut events. Use the MLT file for the full edit.")

    def timecode(frame):
        whole, frame = divmod(frame, fps)
        minutes, sec = divmod(whole, 60)
        hours, minute = divmod(minutes, 60)
        return f"{hours:02}:{minute:02}:{sec:02}:{frame:02}"

    lines = ["TITLE: PMV Maker", "FCM: NON-DROP FRAME", ""]
    for index, entry in enumerate(entries, 1):
        start, end = timecode(int(entry.attrib["in"])), timecode(int(entry.attrib["out"]) + 1)
        lines.extend([f"{index:03d}  AX       V     C        {start} {end} {start} {end}",
                      "* FROM CLIP NAME: " + " ".join(Path(resource).name.splitlines()), ""])
    with Path(output).open("x", encoding="utf-8") as file:
        file.write("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--receipt", type=Path, help="Defaults to the adjacent .settings.json when present")
    parser.add_argument("--scene-threshold", type=float, default=.32)
    parser.add_argument("--edl", type=Path, help="Also write a CMX3600 video cut list")
    args = parser.parse_args()
    output = args.output or args.video.with_suffix(".mlt")
    receipt = json.loads(args.receipt.read_text(encoding="utf-8")) if args.receipt else None
    count = export_shotcut(args.video, output, receipt=receipt, threshold=args.scene_threshold)
    print(f"Wrote {output} with {count} video clips.")
    if args.edl:
        export_edl(output, args.edl)
        print(f"Wrote {args.edl}.")


if __name__ == "__main__":
    main()
