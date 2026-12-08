import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).parents[1] / "companion"))

import server
from creative_edit import FEATURES
from engine import Clip, _filter_complex_file_option, filter_complex_file, probe, run
from renderers.base import RenderRequest
from renderers.ffmpeg import (FfmpegRenderer, VideoSource, concat_path, encoder_args, final_command,
                              frame_bounds, normalize_filters, select_encoder, validate_output)
from renderers.timeline import Segment, dissolve_transitions, tile_bounds, timeline_pieces
from shotcut import export_edl, export_shotcut
from transition_edit import TRANSITIONS, prepare_transitions


class FfmpegCommandTests(unittest.TestCase):
    def test_filter_graph_files_use_the_option_supported_by_ffmpeg(self):
        examples = (
            (b"-filter_complex_script filename", "-filter_complex_script"),
            (b"-filter_complex_script <filename>  deprecated, use -/filter_complex instead", "-/filter_complex"),
            (b"-filter_complex <graph_description>  create a complex filtergraph", "-/filter_complex"),
        )
        self.addCleanup(_filter_complex_file_option.cache_clear)
        path = Path("graphs") / "an audio mix.txt"
        for help_text, option in examples:
            with self.subTest(option=option, help_text=help_text), patch("engine.run", return_value=(help_text, b"")) as ffmpeg:
                _filter_complex_file_option.cache_clear()
                self.assertEqual(filter_complex_file(path), [option, str(path)])
                self.assertEqual(filter_complex_file(path), [option, str(path)])
                ffmpeg.assert_called_once()

    def test_round_timeline_endpoints_instead_of_rounding_durations(self):
        points = [0, .35, .70, 1.05, 1.40, 1.75]
        clips = [Clip(1, "/source.mp4", 2, end - start, start, 0, None, False)
                 for start, end in zip(points, points[1:])]
        bounds = [frame_bounds(clip, 25) for clip in clips]
        self.assertEqual([(0, 9), (9, 18), (18, 26), (26, 35), (35, 44)], bounds)
        self.assertEqual(44, sum(end - start for start, end in bounds))

    def test_transition_occupies_its_existing_frames_at_chunk_boundary(self):
        outgoing = Clip(1, "/a.mp4", 0, 2, 0, 0, None, False)
        incoming = replace(outgoing, path="/b.mp4", record_start=2)
        segments = [Segment(c, Path(c.path), start, end, "full-screen", 0, 0, 320, 180)
                    for c in (outgoing, incoming) for start, end in [frame_bounds(c, 30)]]
        transition, = dissolve_transitions([outgoing, incoming], {"transitionIntensity": .6}, 30)
        pieces = timeline_pieces(segments, 120, [transition])
        self.assertEqual([(0, 56, None), (56, 65, transition), (65, 120, None)], pieces)
        self.assertEqual(120, sum(end - start for start, end, _ in pieces))

    def test_encoder_choices_and_final_mux_flags(self):
        software = {"libsvtav1", "libx264", "libx265"}
        for codec, preferred in zip(("av1", "h264", "h265"), ("libsvtav1", "libx264", "libx265")):
            self.assertEqual(preferred, select_encoder(codec, software))
        with patch("renderers.ffmpeg.hardware_works", side_effect=lambda name, *_: name == "h264_vaapi"):
            self.assertEqual("h264_vaapi", select_encoder("h264", software | {"h264_nvenc", "h264_vaapi"}, "auto"))
            self.assertEqual("libsvtav1", select_encoder("av1", software | {"av1_nvenc"}, "nvenc"))
        command = final_command(Path("/chunks.ffconcat"), "/audio with 'quote'.wav", Path("/out.mp4"),
                                301, 30, "h264_vaapi", "h264", "/dev/dri/renderD128")
        for value in ("/audio with 'quote'.wav", "+faststart", "pipe:1", "192k", "301", "h264_vaapi"):
            self.assertIn(value, command)
        self.assertEqual(["-c:v", "libsvtav1", "-preset", "6", "-crf", "30"], encoder_args("libsvtav1", "av1")[:6])

    def test_concat_path_and_filters(self):
        self.assertEqual("'/tmp/it'\\''s a chunk.nut'", concat_path("/tmp/it's a chunk.nut"))
        with self.assertRaises(ValueError):
            concat_path("/tmp/unsafe\nrecord.nut")
        filters = normalize_filters(25, 320, 240, 26, speed=.5, interpolate=True)
        for expression in ("setpts=(PTS-STARTPTS)/0.5", "minterpolate=fps=25", "trim=end_frame=26", "setsar=1"):
            self.assertIn(expression, filters)
        self.assertEqual(640, sum(tile_bounds("three-pane", i, 640, 360)[2] for i in range(3)))

    def test_probe_preserves_display_and_timing_information(self):
        media = VideoSource.from_probe({"streams": [
            {"codec_type": "video", "width": 720, "height": 576, "sample_aspect_ratio": "16:15",
             "avg_frame_rate": "30000/1001", "r_frame_rate": "60/1", "side_data_list": [{"rotation": -90}]},
            {"codec_type": "audio"}], "format": {"duration": "12.5"}})
        self.assertEqual((Fraction(16, 15), -90, Fraction(30000, 1001), 60, 12.5, True),
                         (media.sar, media.rotation, media.average_fps, media.fps, media.duration, media.has_audio))

    def test_ffmpeg_health_leaves_resolve_adapter_unloaded(self):
        program = '''
import server, sys
server.DEPENDENCIES["state"] = "ready"
status = server.health()
assert status["renderer"] == "ffmpeg", status
assert "resolve_adapter" not in sys.modules
assert "DaVinciResolveScript" not in sys.modules
'''
        subprocess.run([sys.executable, "-c", program], check=True,
                       env={**os.environ, "PYTHONPATH": str(Path(server.__file__).parent), "PMV_RENDERER": "ffmpeg"})


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required")
class FfmpegRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="ffmpeg-tests-")
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.audio = cls.root / "song's mix.wav"
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=250:d=12", str(cls.audio)])
        cls.sources = []
        for index in range(4):
            path = cls.root / f"clip '{index}.mp4"
            run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=12",
                 "-vf", f"hue=h={index * 70}", "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", str(path)])
            cls.sources.append(str(path))

    def render(self, name, clips, options, transitions=(), playback_rates=None, codec="h264"):
        root = self.root / name
        root.mkdir()
        output = root / "render.mp4"
        logs = []
        request = RenderRequest(clips, str(self.audio), str(output), 320, 180, 30,
                                dict(options, outputCodec=codec), root, threading.Event(), lambda *_: None,
                                duration=12, transitions=list(transitions), playback_rates=playback_rates or {},
                                log=logs.append)
        receipt = FfmpegRenderer().render(request)
        self.assertEqual("ffmpeg", receipt["renderer"])
        self.assertEqual(360, receipt["frameCount"])
        self.assertTrue(any("-progress pipe:1" in line for line in logs))
        validate_output(output, 360, 320, 180, 30, codec)
        return output

    def test_twelve_second_layouts_and_all_transition_families(self):
        for role, panes in (("full-screen", 1), ("grid", 4), ("three-pane", 3)):
            with self.subTest(role=role):
                clips = [Clip((tile + cut) % 4, self.sources[(tile + cut) % 4], cut * .4, 2, cut * 2,
                              tile, None, False, crop_center=.65, face_track=((0, .60), (1, .64)) if tile == 1 else (),
                              mirrored=tile == 2, layout_role=role)
                         for cut in range(6) for tile in range(panes)]
                options = {"layoutModes": [role], "selectionMode": "face", "transitionsManaged": True}
                work = self.root / f"transitions-{role}"
                overlays, transitions = prepare_transitions(
                    clips, [], options, work, 320, 180, 30, threading.Event(), lambda *_: None,
                    native_families=("slideTransitions",))
                # All five families are planned, with morph allowed to fall back
                # on dissimilar synthetic shots just as in an ordinary render.
                self.assertEqual(5, len(transitions))
                self.assertTrue(set(TRANSITIONS[:-1]) <= {t["family"] for t in transitions})
                self.assertTrue(any(t.get("fallback") or t["family"] == "smoothMorph" for t in transitions))
                with patch("renderers.timeline.CHUNK_PIECES", 2):
                    self.render(role, [*clips, *overlays], options, transitions)

    def test_dissolve_and_constant_speed_encode_at_exact_length(self):
        clips = [Clip(1, self.sources[0], 0, 6, 0, 0, None, False),
                 Clip(2, self.sources[1], 0, 6, 6, 0, None, False)]
        output = self.render("speed", clips, {"transitionFamilies": ["dissolve"]}, playback_rates={1: .6})
        project = output.with_suffix(".mlt")
        count = export_shotcut(output, project, receipt={"clips": [{"record_start": c.record_start} for c in clips]})
        self.assertEqual(2, count)
        root = ElementTree.parse(project)
        entries = root.findall("./playlist[@id='video']/entry")
        self.assertEqual([("0", "179"), ("180", "359")], [(e.get("in"), e.get("out")) for e in entries])
        self.assertEqual("359", root.find("./playlist[@id='audio']/entry").get("out"))

    def test_shotcut_detects_cut_without_receipt_and_exports_edl(self):
        video = self.root / "no-receipt.mp4"
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x180:r=30:d=1",
             "-f", "lavfi", "-i", "color=white:s=320x180:r=30:d=1",
             "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-c:v", "libx264",
             "-threads", "2", str(video)])
        project = video.with_suffix(".mlt")
        self.assertEqual(2, export_shotcut(video, project))
        out = video.with_suffix(".edl")
        export_edl(project, out)
        text = out.read_text()
        self.assertIn("FCM: NON-DROP FRAME", text)
        self.assertIn("00:00:01:00 00:00:02:00", text)

    def test_av1_and_hevc_software_profiles(self):
        for codec in ("av1", "h265"):
            with self.subTest(codec=codec), patch.dict(os.environ, {"PMV_HW_ENCODER": "off"}):
                self.render(codec, [Clip(1, self.sources[0], 0, 12, 0, 0, None, False)], {}, codec=codec)

    def test_authenticated_job_produces_receipt_and_shotcut_project(self):
        jobs, previous_token = server.JOBS, server.TOKEN
        server.TOKEN = "a" * 32
        server.JOBS = {}
        listener = server.CompanionHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(listener.server_close)
        self.addCleanup(listener.shutdown)
        self.addCleanup(setattr, server, "TOKEN", previous_token)
        self.addCleanup(setattr, server, "JOBS", jobs)
        base = f"http://127.0.0.1:{listener.server_port}"
        headers = {"Authorization": "Bearer " + server.TOKEN, "Content-Type": "application/json"}
        root = self.root / "http"
        options = dict.fromkeys(FEATURES, False) | {"songTrimEnd": 2.5, "sourceAudio": "muted",
                                                    "outputCodec": "h264", "saveShotcutProject": True}
        source = {"id": 1, "path": self.sources[0], "width": 320, "height": 180, "fps": 30, "duration": 12,
                  "segments": [{"id": 7, "start": 0, "end": 12}], "tagOnly": True}
        payload = {"sources": [source], "audio": {"kind": "file", "path": str(self.audio)}, "outputFolder": str(root),
                   "skipSetupChecks": True, "options": options, "orderNumber": 7, "variantName": "HTTP", "variantIndex": 1}
        with patch.dict(os.environ, {"PMV_RENDERER": "ffmpeg"}), patch.dict(server.DEPENDENCIES, {"state": "ready"}):
            health = json.load(urlopen(Request(base + "/health", headers=headers), timeout=5))
            self.assertFalse(health["supportsDrp"])
            job = json.load(urlopen(Request(base + "/jobs", json.dumps(payload).encode(), headers), timeout=5))
            for _ in range(240):
                job = json.load(urlopen(Request(base + "/jobs/" + job["id"], headers=headers), timeout=5))
                if job["state"] in ("failed", "cancelled", "complete"):
                    break
                time.sleep(.25)
            self.assertEqual("complete", job["state"], job.get("error"))
        output = root / "PMVMAKER_ORDER7_HTTP_1.mp4"
        self.assertEqual(str(output), job["outputPath"])
        receipt = json.loads(output.with_suffix(".settings.json").read_text())
        self.assertEqual("ffmpeg", receipt["renderer"])
        self.assertTrue(receipt["ffmpegVersion"].startswith("ffmpeg version"))
        self.assertEqual("h264", probe(output)["streams"][0]["codec_name"])
        self.assertTrue(output.with_suffix(".mlt").is_file())
