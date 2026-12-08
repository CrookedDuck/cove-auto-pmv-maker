"""Run in the signed-in Windows session: python server.py --token <random-secret>."""
from __future__ import annotations

import argparse
import base64
import ctypes
import gzip
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir, mkdtemp
from urllib.parse import parse_qs, urlparse

from engine import COMMAND_LOG, audio_duration, beat_grid, choose_format, edit_plan, layout_modes, mix_audio, output_stem, prepare_audio, reserve_output, sanitize
from creative_edit import FEATURES, enabled, direct, prepare_creative_clips
from transition_edit import TRANSITIONS, plan_transitions, prepare_transitions
from media_compat import needs_reencode, prepare_resolve_clips
from renderers.base import RenderRequest, get_renderer, renderer_name

JOBS = {}
SUBMISSION_IDS = {}
RESOURCE_JOBS = {}
RESOURCE_DELETIONS = set()
LOCK = threading.Lock()
RENDER_LOCK = threading.Lock()
PREPARE_LOCK = threading.Lock()
# At most one render plus one preparing/ready edit across ALL submitted orders.
PIPELINE_SLOTS = threading.BoundedSemaphore(2)
RESOLVE_STATUS = {"ok": False, "error": "The renderer is busy. Status will refresh after the current render."}


@contextmanager
def pipeline_slot(gate, cancelled):
    acquired = False
    try:
        while not acquired:
            if cancelled.is_set():
                raise InterruptedError("Cancelled while waiting for a pipeline stage")
            acquired = gate.acquire(timeout=.1)
        if cancelled.is_set():
            raise InterruptedError("Cancelled while waiting for a pipeline stage")
        yield
    finally:
        if acquired:
            gate.release()


def health_snapshot(*, allow_launch=False):
    global RESOLVE_STATUS
    # HTTP status checks must not call Resolve's scripting API during a render.
    if not RENDER_LOCK.acquire(blocking=False):
        return dict(RESOLVE_STATUS, busy=True)
    try:
        status = health(allow_launch=allow_launch)
        RESOLVE_STATUS = dict(status)
        return status
    finally:
        RENDER_LOCK.release()

PICKER_LOCK = threading.Lock()
TOKEN = ""
VALIDATION_STATE = {"state": "idle", "progress": 0, "message": "Not run", "error": None}
UPLOAD_ROOT = Path(gettempdir()) / "cove-pmv-song-uploads"
REFERENCE_ROOT = Path(gettempdir()) / "cove-pmv-face-references"
UPLOAD_EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".aiff"}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
DEPENDENCIES = {"state": "checking", "message": "Checking Python components"}


def prepare_dependencies():
    missing = []
    for module in ("cv2", "numpy", "scenedetect", "yt_dlp"):
        try:
            importlib.import_module(module)
        except Exception:
            missing.append(module)
    if not missing:
        DEPENDENCIES.update(state="ready", message="Python components ready")
        return
    if renderer_name() == "ffmpeg":
        DEPENDENCIES.update(state="failed", message="Install companion/requirements.txt in the active Python environment: " + ", ".join(missing))
        return
    DEPENDENCIES.update(state="installing", message="Installing Python components: " + ", ".join(missing))
    try:
        result = subprocess.run([sys.executable, "-m", "pip", "install",
                                 *([] if sys.prefix != sys.base_prefix else ["--user"]), "-r",
                                 str(Path(__file__).with_name("requirements-resolve.txt"))],
                                capture_output=True, text=True, timeout=600)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout)[-1200:])
        importlib.invalidate_caches()
        remaining = []
        for module in missing:
            try:
                importlib.import_module(module)
            except Exception:
                remaining.append(module)
        if remaining:
            raise RuntimeError("Still missing after installation: " + ", ".join(remaining))
        DEPENDENCIES.update(state="ready", message="Python components ready")
    except Exception as exc:
        DEPENDENCIES.update(state="failed", message="Python components could not be installed: " + str(exc))


def cleanup_uploads():
    cutoff = time.time() - 7 * 24 * 60 * 60
    if UPLOAD_ROOT.exists():
        for path in UPLOAD_ROOT.iterdir():
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
    if REFERENCE_ROOT.exists():
        for path in REFERENCE_ROOT.iterdir():
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)


def face_references(rows):
    result = []
    for row in rows:
        reference_id = row.get("referenceId", "")
        if not re.fullmatch(r"[0-9a-f]{32}", reference_id):
            raise ValueError("Invalid face reference ID")
        path = REFERENCE_ROOT / reference_id
        if not path.is_file():
            raise ValueError("Performer face reference expired; create the job again")
        result.append({"performerId": int(row["performerId"]), "performerName": str(row.get("performerName") or "")[:200],
                       "dataBase64": base64.b64encode(path.read_bytes()).decode("ascii")})
    return result


def uploaded_song(upload_id):
    if not isinstance(upload_id, str) or re.fullmatch(r"[0-9a-f]{32}", upload_id) is None:
        raise ValueError("Invalid uploaded song ID")
    matches = [path for path in UPLOAD_ROOT.glob(upload_id + ".*") if path.suffix in UPLOAD_EXTENSIONS]
    if len(matches) != 1 or not matches[0].is_file():
        raise ValueError("Uploaded song is missing. Choose the file again in Create PMV.")
    return matches[0]


def retain_job_resources(job_id, payload):
    """Called under LOCK before acceptance; cleanup cannot invalidate accepted jobs."""
    if job_id in RESOURCE_JOBS:
        return
    resources = set()
    audio = payload.get("audio") or {}
    if audio.get("kind") == "upload":
        uploaded_song(audio.get("uploadId"))
        resources.add(("upload", audio["uploadId"]))
    for reference in payload.get("references") or []:
        reference_id = reference.get("referenceId", "")
        if not re.fullmatch(r"[0-9a-f]{32}", reference_id) or not (REFERENCE_ROOT / reference_id).is_file():
            raise ValueError("Performer reference expired; create the job again")
        resources.add(("reference", reference_id))
    RESOURCE_JOBS[job_id] = resources


def collect_resources():
    # Caller holds LOCK. Remove only resources with no accepted job using them.
    used = set().union(*RESOURCE_JOBS.values()) if RESOURCE_JOBS else set()
    for resource in list(RESOURCE_DELETIONS - used):
        kind, resource_id = resource
        paths = list(UPLOAD_ROOT.glob(resource_id + ".*")) if kind == "upload" else [REFERENCE_ROOT / resource_id]
        try:
            for path in paths:
                path.unlink(missing_ok=True)
        except OSError:
            # A decoder/antivirus may briefly hold a file. Retry on the next
            # cleanup request instead of leaving an otherwise finished job live.
            continue
        RESOURCE_DELETIONS.discard(resource)


def delete_resource(kind, resource_id):
    if not isinstance(resource_id, str) or not re.fullmatch(r"[0-9a-f]{32}", resource_id):
        return
    with LOCK:
        RESOURCE_DELETIONS.add((kind, resource_id))
        collect_resources()


def delete_uploaded_song(upload_id):
    delete_resource("upload", upload_id)


def release_job_resources(job_id):
    with LOCK:
        RESOURCE_JOBS.pop(job_id, None)
        collect_resources()


def pick_folder(initial_path="", title="Choose a folder"):
    if os.name != "nt":
        raise RuntimeError("Enter a folder path in Cove settings or use Cove's library browser.")
    if not PICKER_LOCK.acquire(blocking=False):
        raise RuntimeError("A folder dialog is already open on the Windows desktop.")
    try:
        command = ["powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File",
                   str(Path(__file__).with_name("Pick Folder.ps1")), "-InitialPath", initial_path, "-Title", title]
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=600, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise RuntimeError("Windows folder dialog failed: " + (result.stderr.strip() or result.stdout.strip())[-500:])
        chosen = next((line.removeprefix("PMV_PICKED:").strip() for line in result.stdout.splitlines()
                       if line.startswith("PMV_PICKED:")), "")
        if not chosen:
            return {"cancelled": True}
        if not Path(chosen).is_dir():
            raise RuntimeError("The selected folder is no longer available on the Windows desktop.")
        return {"path": str(Path(chosen).resolve())}
    finally:
        PICKER_LOCK.release()


def validate_renderer():
    """Exercise every style, layout, and source-audio combination."""
    name = "Resolve" if renderer_name() == "resolve" else "FFmpeg"
    with RENDER_LOCK, PREPARE_LOCK:
        try:
            VALIDATION_STATE.update(state="running", progress=0, message=f"Preparing {name} fixtures", error=None)
            from smoke import main as smoke_main

            def update(done, total, name):
                VALIDATION_STATE.update(progress=round(done * 100 / total), message=f"Checked {done}/{total}: {name}")

            smoke_main(automated=True, progress=update)
            VALIDATION_STATE.update(state="complete", progress=100, message=f"{name} compatibility check passed")
        except Exception as exc:
            VALIDATION_STATE.update(state="failed", error=str(exc), message=f"{name} compatibility check failed")
            traceback.print_exc()


def connect(**kwargs):
    from resolve_adapter import connect as resolve_connect
    return resolve_connect(**kwargs)


def health(*, allow_launch=False):
    name = renderer_name()
    capabilities = {"renderer": name, "supportsDrp": name == "resolve", "supportsShotcut": name == "ffmpeg",
                    "supportsFolderPicker": os.name == "nt" and name == "resolve"}
    if DEPENDENCIES["state"] != "ready":
        return {"ok": False, "error": DEPENDENCIES["message"], **capabilities}
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        return {"ok": False, "error": "Missing tools: " + ", ".join(missing), **capabilities}
    if name == "ffmpeg":
        try:
            return dict(capabilities, **(get_renderer().health() | {"ytDlp": importlib.util.find_spec("yt_dlp") is not None}))
        except (OSError, RuntimeError, ValueError) as exc:
            return {"ok": False, "error": str(exc), **capabilities}
    from resolve_adapter import VALIDATION, VALIDATION_SCHEMA
    try:
        resolve = connect(require_validation=False, allow_launch=allow_launch)
        product = resolve.GetProductName()
        version = resolve.GetVersionString()
        if "Studio" not in product:
            return {"ok": False, "error": "DaVinci Resolve Studio is required", "product": product, "version": version}
        try:
            marker = json.loads(VALIDATION.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        validated = marker.get("product") == product and marker.get("version") == version and marker.get("schema") == VALIDATION_SCHEMA
        return {"ok": True, "validated": validated, "product": product, "version": version,
                "ytDlp": importlib.util.find_spec("yt_dlp") is not None,
                **capabilities}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def watch_parent(pid):
    """Exit a managed companion when its Cove desktop process exits unexpectedly."""
    if os.name != "nt" or pid <= 0:
        return
    kernel = ctypes.windll.kernel32
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return
    try:
        kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
    finally:
        kernel.CloseHandle(handle)
    os._exit(0)


def preflight(payload):
    using_resolve = renderer_name() == "resolve"
    sources = payload.get("sources") or []
    if not sources:
        raise ValueError("Select at least one source video")
    for source in sources:
        path = source.get("path", "")
        if not Path(path).is_file():
            raise ValueError(("Resolve" if using_resolve else "Companion") + " cannot read source: " + path)
        if using_resolve and needs_reencode(path) and not (payload.get("options") or {}).get("reencodeIncompatibleContainers", True):
            raise ValueError("Resolve cannot import Windows Media source while re-encoding is disabled: " + path)
    audio = payload.get("audio") or {}
    if audio.get("kind") == "youtube":
        if (shutil.which("yt-dlp") is None if using_resolve else importlib.util.find_spec("yt_dlp") is None):
            raise ValueError("yt-dlp is required for YouTube audio")
    elif audio.get("kind") == "upload":
        audio["path"] = str(uploaded_song(audio.get("uploadId")))
    elif not Path(audio.get("path", "")).is_file():
        raise ValueError(("Resolve" if using_resolve else "Companion") + " cannot read backing audio: " + audio.get("path", ""))
    folder = Path(payload.get("outputFolder") or "")
    if not folder.is_absolute():
        raise ValueError("Output folder must be absolute")
    folder.mkdir(parents=True, exist_ok=True)
    if not os.access(folder, os.W_OK):
        raise ValueError("Output folder is not writable")
    if using_resolve and payload.get("projectFolder"):
        project_folder = Path(payload["projectFolder"])
        if not project_folder.is_absolute():
            raise ValueError("Project folder must be absolute")
        project_folder.mkdir(parents=True, exist_ok=True)
    return sources


def check_render_codec(payload):
    requested_codec = payload.get("outputCodec") or (payload.get("options") or {}).get("outputCodec")
    if renderer_name() == "ffmpeg":
        get_renderer().check_codec(requested_codec or "av1")
        return
    if requested_codec:
        from resolve_adapter import select_render_profile
        resolve = connect(require_validation=False, allow_launch=True)
        manager = resolve.GetProjectManager()
        current = manager.GetCurrentProject()
        temporary_name = None
        if current is None:
            temporary_name = f"PMV_Codec_Check_{uuid.uuid4().hex[:10]}"
            current = manager.CreateProject(temporary_name)
            if current is None:
                raise RuntimeError("Resolve could not create a temporary project to check the selected MP4 codec")
        previous = current.GetCurrentRenderFormatAndCodec() or {}
        try:
            select_render_profile(current, requested_codec)
        finally:
            if temporary_name:
                manager.CloseProject(current)
                manager.DeleteProject(temporary_name)
            elif previous.get("format") and previous.get("codec"):
                current.SetCurrentRenderFormatAndCodec(previous["format"], previous["codec"])



def log_job_event(state, message, level="info"):
    """Keep ordered diagnostics until Cove has polled and written them to its logs."""
    with state["eventLock"]:
        state["eventSequence"] += 1
        state["events"].append({"sequence": state["eventSequence"], "level": level,
                                "message": str(message)})
        if len(state["events"]) > 4000:
            del state["events"][:len(state["events"]) - 4000]


def job_snapshot(state, after=0):
    with state["eventLock"]:
        result = {k: v for k, v in state.items() if k not in ("cancelEvent", "eventLock", "events")}
        events = state["events"]
        if events and after < events[0]["sequence"] - 1:
            result["events"] = [{"sequence": events[0]["sequence"] - 1, "level": "warning",
                                 "message": "Some companion diagnostics expired before Cove fetched them."}]
            result["events"].extend(event for event in events if event["sequence"] > after)
        else:
            result["events"] = [event for event in events if event["sequence"] > after]
        result["events"] = result["events"][:250]
        return result


@contextmanager
def order_temp(renderer, log):
    if renderer != "ffmpeg" or os.getenv("PMV_KEEP_TEMP") != "1":
        with TemporaryDirectory(prefix="pmvmaker-") as directory:
            yield directory
        return
    directory = mkdtemp(prefix="pmvmaker-")
    try:
        yield directory
    except InterruptedError:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    except Exception:
        log(f"Kept failed order intermediates at {directory}")
        raise
    else:
        shutil.rmtree(directory, ignore_errors=True)


def do_job(job_id, payload):
    global RESOLVE_STATUS
    state = JOBS[job_id]
    cancelled = state["cancelEvent"]
    marker = None
    output_path = None
    shotcut_path = None
    receipt_path = None
    project_media_dir = None

    def update(progress, message):
        state.update(progress=progress, message=message)
        log_job_event(state, message)

    terminal = {}
    command_log = COMMAND_LOG.set(lambda message: log_job_event(state, message))
    try:
        renderer = get_renderer()
        with LOCK:
            retain_job_resources(job_id, payload)
        state.update(stage="queued")
        update(0, "Waiting for preparation slot")
        with pipeline_slot(PIPELINE_SLOTS, cancelled), order_temp(
                renderer.name, lambda message: log_job_event(state, message, "warning")) as temp:
            with pipeline_slot(PREPARE_LOCK, cancelled):
                state.update(state="running", stage="preparing")
                update(1, "Checking media paths")
                sources = preflight(payload)
                options = payload.get("options") or {}
                options["layout"] = options.get("layout", "full-screen")
                modes = layout_modes(options)
                width, height, fps = choose_format(sources, options["layout"], options)
                update(5, "Preparing backing song")
                song = prepare_audio(payload["audio"], temp, cancelled)
                full = audio_duration(song)
                trim_start = float(options.get("songTrimStart") or 0)
                trim_end = float(options.get("songTrimEnd") or full)
                if options.get("previewSeconds"):
                    trim_end = min(trim_end, trim_start + float(options["previewSeconds"]))
                if trim_start < 0 or trim_end > full or trim_end - trim_start < 2:
                    raise ValueError("Song trim must leave at least two seconds")
                update(12, "Analyzing beats and phrases")
                beats = beat_grid(song, trim_start, trim_end, cancelled, options.get("beatsPerBar", "auto"))
                update(25, f"Finding usable footage in {len(sources)} eligible videos")
                from advanced_edit import edit_plan as advanced_plan
                from layout_edit import edit_plan as layout_plan
                planner = advanced_plan if modes == ["full-screen"] else layout_plan
                clips = planner(sources, beats, options, options["layout"], cancelled, update,
                                face_references(payload.get("references") or []),
                                lambda message: log_job_event(state, message))
                plans = []
                if any(enabled(options, key) for key in FEATURES if key != "automaticPacing" and key not in TRANSITIONS):
                    clips, plans = direct(clips, beats, options, cancelled, update)
                if cancelled.is_set():
                    raise InterruptedError("Cancelled")
                used_video_ids = sorted({c.video_id for c in clips})
                used_segment_ids = sorted({int(segment["id"]) for clip in clips for source in sources
                                           if int(source["id"]) == clip.video_id
                                           for segment in source.get("segments") or []
                                           if clip.source_start < float(segment["end"])
                                           and clip.source_start + clip.duration > float(segment["start"])})
                matched_performer_ids = sorted({c.matched_performer_id for c in clips if c.matched_performer_id is not None})
                stem = output_stem(sources, clips, payload.get("launchName"))
                if payload.get("orderNumber"):
                    number = str(payload["orderNumber"])
                    if not number.isdigit() or len(number) > 20:
                        raise ValueError("Invalid comparison order number")
                    stem = f"PMVMAKER_ORDER{number}_{sanitize(payload.get('variantName') or stem.removeprefix('PMVMAKER_'))}_{int(payload.get('variantIndex', 1))}"
                sidecars = (".settings.json",) if renderer.name == "ffmpeg" else ()
                if renderer.name == "ffmpeg" and options.get("saveShotcutProject"):
                    sidecars += (".mlt",)
                output_path, marker = reserve_output(payload["outputFolder"], stem, payload.get("projectFolder", ""),
                                                     renderer.supports_drp and bool(options.get("saveProject")),
                                                     sidecars=sidecars)
                if renderer.supports_drp and options.get("saveProject"):
                    # A .drp references its audio file by path. Keep the final
                    # mix with the project instead of leaving it in a temp dir.
                    media_candidate = Path(payload.get("projectFolder") or payload["outputFolder"]) / \
                        f"{Path(output_path).stem}_media_{job_id[:8]}"
                    media_candidate.mkdir(parents=True, exist_ok=False)
                    project_media_dir = media_candidate
                resolve_clips = clips
                if plans:
                    prepare_effects = prepare_creative_clips
                    if renderer.name == "ffmpeg":
                        from renderers.effects import prepare_effects
                    resolve_clips = prepare_effects(clips, plans, options,
                        (project_media_dir or Path(temp)) / "effects", fps, cancelled, update)
                update(50, f"Mixing backing song and source accents from {len(clips)} clips")
                mix = mix_audio(song, resolve_clips, options, temp, beats[-1], trim_start, cancelled)
                render_mix = mix
                if project_media_dir:
                    render_mix = str(project_media_dir / "final-mix.wav")
                    shutil.copy2(mix, render_mix)
                if renderer.name == "resolve" and any(needs_reencode(clip.path) for clip in resolve_clips):
                    if not options.get("reencodeIncompatibleContainers", True):
                        raise ValueError("Windows Media source selected while re-encoding is disabled")
                    media_dir = project_media_dir or Path(temp) / "resolve-media"
                    resolve_clips = prepare_resolve_clips(resolve_clips, media_dir, cancelled, update)
                transition_kwargs = {}
                transition_clips = resolve_clips
                if renderer.name == "ffmpeg":
                    native_families = ("slideTransitions",)
                    planned = plan_transitions(resolve_clips, beats, options, fps)
                    transition_kwargs = {"native_families": native_families, "plans": planned}
                    if not plans and any(plan["family"] not in native_families for plan in planned):
                        from renderers.effects import normalize_effect_inputs
                        transition_clips = normalize_effect_inputs(resolve_clips, Path(temp) / "transition-inputs", cancelled)
                overlays, transitions = prepare_transitions(transition_clips, beats, options,
                    (project_media_dir or Path(temp)) / "transitions", width, height, fps, cancelled, update,
                    **transition_kwargs)
                if renderer.name == "ffmpeg" and "dissolve" in (options.get("transitionFamilies") or []):
                    from renderers.timeline import dissolve_transitions
                    transitions.extend(dissolve_transitions(resolve_clips, options, fps, transitions))
                resolve_clips = [*resolve_clips, *overlays]
                effect_counts = {}
                for plan in plans:
                    for effect in (plan.get("dominant"), plan.get("look"), "highlightBloom" if plan.get("bloom") else None):
                        if effect:
                            effect_counts[effect] = effect_counts.get(effect, 0) + 1
                for transition in transitions:
                    if not transition.get("skipped"):
                        key = transition["family"]
                        effect_counts[key] = effect_counts.get(key, 0) + 1
                log_job_event(state, "Effect plan: " + ", ".join(f"{key}={count}" for key, count in effect_counts.items()))
            state.update(stage="waiting-render")
            update(52, f"Effects ready; waiting for {renderer.name} render slot")
            with pipeline_slot(RENDER_LOCK, cancelled):
                state.update(stage="rendering")
                update(52, f"Checking {renderer.name} and render codec")
                status = health(allow_launch=True)
                RESOLVE_STATUS = dict(status)
                if not status["ok"]:
                    raise RuntimeError(status["error"])
                skip_checks = bool(payload.get("skipSetupChecks"))
                if not skip_checks and not status.get("validated"):
                    raise RuntimeError(f"Run the compatibility check for this companion and {renderer.name} version first")
                check_render_codec(payload)
                update(52, f"Preparing {len(used_video_ids)} used videos and {len(transitions)} transitions")
                render_options = dict(options, creativePrepared=bool(plans), creativeManaged=True, transitionsManaged=True)
                renderer_receipt = renderer.render(RenderRequest(
                    resolve_clips, render_mix, output_path, width, height, fps, render_options,
                    Path(temp), cancelled, update, project_folder=payload.get("projectFolder", ""),
                    require_validation=not skip_checks, media_dir=project_media_dir or Path(temp) / "resolve-media",
                    duration=beats[-1], transitions=transitions, log=lambda message: log_job_event(state, message),
                ))
            receipt = {"schema": 2, "orderNumber": payload.get("orderNumber"),
                       "variantIndex": payload.get("variantIndex", 1), "name": payload.get("variantName"),
                       "options": options, "tempo": getattr(beats, "tempo", 0), "beatConfidence": getattr(beats, "confidence", 0),
                       "sections": getattr(beats, "sections", ()), "clips": [asdict(clip) for clip in clips], "effects": plans,
                       "transitions": transitions, "effectCounts": effect_counts,
                       "outputPath": output_path, "resolveVersion": status.get("version") if renderer.supports_drp else None,
                       **renderer_receipt}
            if renderer.name == "ffmpeg" and options.get("saveShotcutProject"):
                from shotcut import export_shotcut
                output = Path(output_path)
                project = output.with_suffix(".mlt")
                export_shotcut(output, project, receipt=receipt)
                shotcut_path = project
                receipt["shotcutProject"] = str(project)
            settings_path = Path(output_path).with_suffix(".settings.json")
            with settings_path.open("x" if renderer.name == "ffmpeg" else "w", encoding="utf-8") as file:
                receipt_path = settings_path
                json.dump(receipt, file, indent=2)
            log_job_event(state, f"Render complete: {len(clips)} timeline clips from "
                                f"{len(used_video_ids)} source videos; output {output_path}")
            terminal = dict(state="complete", progress=100, message="PMV rendered", outputPath=output_path,
                         usedVideoIds=used_video_ids, usedSegmentIds=used_segment_ids,
                         matchedPerformerIds=matched_performer_ids)
    except InterruptedError:
        log_job_event(state, "Render cancelled", "warning")
        terminal = dict(state="cancelled", message="Render cancelled")
    except Exception as exc:
        log_job_event(state, "Render failed: " + str(exc), "error")
        terminal = dict(state="failed", error=str(exc), message="Render failed")
        traceback.print_exc()
    finally:
        try:
            if (payload.get("audio") or {}).get("kind") == "upload" and not payload.get("retainUpload"):
                delete_uploaded_song(payload["audio"].get("uploadId"))
            release_job_resources(job_id)
            if terminal.get("state") != "complete":
                for path in (output_path, receipt_path, shotcut_path):
                    if path is not None:
                        Path(path).unlink(missing_ok=True)
            if project_media_dir and terminal.get("state") != "complete":
                shutil.rmtree(project_media_dir, ignore_errors=True)
        except OSError as exc:
            log_job_event(state, "Temporary media cleanup will need attention: " + str(exc), "warning")
        finally:
            if marker:
                try:
                    marker.unlink(missing_ok=True)
                except OSError as exc:
                    log_job_event(state, "Output reservation cleanup needs attention: " + str(exc), "warning")
            COMMAND_LOG.reset(command_log)
            state.update(**terminal, stage=terminal["state"])


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, data):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        import hmac
        bearer = self.headers.get("Authorization", "")
        if not hmac.compare_digest(bearer, "Bearer " + TOKEN):
            self.reply(401, {"error": "Unauthorized"})
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        path = urlparse(self.path).path
        if path == "/ready":
            return self.reply(200, {"ok": True})
        if path == "/health":
            return self.reply(200, health_snapshot(allow_launch=parse_qs(urlparse(self.path).query).get("launch") == ["1"]))
        if path == "/validation":
            state = dict(VALIDATION_STATE)
            if state["state"] == "idle":
                current = health_snapshot()
                if current.get("validated"):
                    state.update(state="complete", progress=100,
                                 message=f"{current.get('product', 'Renderer')} compatibility check passed")
            return self.reply(200, state)
        if path.startswith("/jobs/"):
            state = JOBS.get(path.split("/")[-1])
            if state is None:
                return self.reply(404, {"error": "Job not found"})
            try:
                after = max(0, int(parse_qs(urlparse(self.path).query).get("after", ["0"])[0]))
            except ValueError:
                return self.reply(400, {"error": "Invalid event cursor"})
            return self.reply(200, job_snapshot(state, after))
        self.reply(404, {"error": "Not found"})

    def do_POST(self):
        if not self.authorized():
            return
        path = urlparse(self.path).path
        if path == "/references":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                performer_id = int(self.headers.get("X-PMV-Performer-Id", "0"))
                if length <= 0 or length > 10_000_000 or performer_id <= 0:
                    raise ValueError("Invalid performer reference image")
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("Performer reference upload ended early")
                REFERENCE_ROOT.mkdir(parents=True, exist_ok=True)
                reference_id = uuid.uuid4().hex
                (REFERENCE_ROOT / reference_id).write_bytes(raw)
                return self.reply(201, {"referenceId": reference_id})
            except Exception as exc:
                return self.reply(400, {"message": str(exc)})
        if path == "/uploads":
            target = None
            try:
                length = int(self.headers.get("Content-Length", "0"))
                extension = self.headers.get("X-PMV-Extension", "").lower()
                if length <= 0 or length > MAX_UPLOAD_BYTES or extension not in UPLOAD_EXTENSIONS:
                    raise ValueError("Choose an audio file under 200 MB (MP3, WAV, FLAC, M4A, AAC, OGG, OPUS, or AIFF).")
                cleanup_uploads()
                UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
                upload_id = uuid.uuid4().hex
                target = UPLOAD_ROOT / (upload_id + extension)
                remaining = length
                with target.open("xb") as stream:
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("Song upload ended early")
                        stream.write(chunk)
                        remaining -= len(chunk)
                if audio_duration(str(target)) < 2:
                    raise ValueError("Choose a song at least two seconds long")
                return self.reply(201, {"uploadId": upload_id})
            except Exception as exc:
                if target is not None:
                    target.unlink(missing_ok=True)
                return self.reply(400, {"message": str(exc)})
        if path == "/pick-folder":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 4096:
                    raise ValueError("Invalid folder request")
                payload = json.loads(self.rfile.read(length))
                title = payload.get("title", "Choose a folder")
                initial = payload.get("initialPath", "")
                if not isinstance(title, str) or not isinstance(initial, str) or len(title) > 100 or len(initial) > 2048:
                    raise ValueError("Invalid folder request")
                return self.reply(200, pick_folder(initial, title))
            except Exception as exc:
                return self.reply(400, {"message": str(exc)})
        if path == "/validation":
            with LOCK:
                if VALIDATION_STATE["state"] in ("queued", "running"):
                    return self.reply(200, dict(VALIDATION_STATE))
                VALIDATION_STATE.update(state="queued", progress=0, message="Waiting for render queue", error=None)
                threading.Thread(target=validate_renderer, daemon=True).start()
            return self.reply(202, dict(VALIDATION_STATE))
        if path not in ("/jobs", "/preflight"):
            return self.reply(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            print(f"[PMV companion] {path} request: {length} bytes, encoding={self.headers.get('Content-Encoding', 'identity')}",
                  file=sys.stderr, flush=True)
            if length <= 0 or length > 4_000_000:
                raise ValueError("Invalid job size")
            raw = self.rfile.read(length)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
                if len(raw) > 32_000_000:
                    raise ValueError("PMV job expands beyond the 32 MB limit")
            payload = json.loads(raw)
            request_id = self.headers.get("X-PMV-Request-Id", "") if path == "/jobs" else ""
            if request_id and not re.fullmatch(r"[0-9a-f]{32}", request_id):
                raise ValueError("Invalid PMV request ID")
            if request_id:
                with LOCK:
                    existing_id = SUBMISSION_IDS.get(request_id)
                    existing = JOBS.get(existing_id) if existing_id else None
                if existing is not None:
                    return self.reply(202, job_snapshot(existing))
            preflight(payload)
            if path == "/preflight":
                return self.reply(200, {"ok": True})
            job_id = uuid.uuid4().hex
            state = {"id": job_id, "state": "queued", "progress": 0, "message": "Queued",
                     "outputPath": None, "usedVideoIds": [], "usedSegmentIds": [], "error": None,
                     "cancelEvent": threading.Event(), "eventLock": threading.Lock(),
                     "eventSequence": 0, "events": []}
            with LOCK:
                if request_id in SUBMISSION_IDS:
                    return self.reply(202, job_snapshot(JOBS[SUBMISSION_IDS[request_id]]))
                retain_job_resources(job_id, payload)
                JOBS[job_id] = state
                if request_id:
                    SUBMISSION_IDS[request_id] = job_id
            log_job_event(state, "Queued PMV render")
            threading.Thread(target=do_job, args=(job_id, payload), daemon=True).start()
            print(f"[PMV companion] accepted job {job_id[:8]} with {len(payload.get('sources') or [])} sources",
                  file=sys.stderr, flush=True)
            self.reply(202, job_snapshot(state))
        except Exception as exc:
            print(f"[PMV companion] {path} rejected: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            self.reply(400, {"error": str(exc)})

    def do_DELETE(self):
        if not self.authorized():
            return
        path = urlparse(self.path).path
        if path.startswith("/references/"):
            reference_id = path.split("/")[-1]
            if not re.fullmatch(r"[0-9a-f]{32}", reference_id):
                return self.reply(400, {"message": "Invalid face reference ID"})
            delete_resource("reference", reference_id)
            return self.reply(200, {"deleted": True})
        if path.startswith("/uploads/"):
            delete_uploaded_song(path.split("/")[-1])
            return self.reply(200, {"deleted": True})
        if not path.startswith("/jobs/"):
            return self.reply(404, {"error": "Not found"})
        state = JOBS.get(path.split("/")[-1])
        if state is None:
            return self.reply(404, {"error": "Job not found"})
        state["cancelEvent"].set()
        self.reply(202, {"message": "Cancellation requested"})


class CompanionHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.environ.get("COVE_PMV_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--token", default=os.environ.get("COVE_PMV_TOKEN", ""))
    args = parser.parse_args()
    if len(args.token) < 24:
        parser.error("Provide a random token of at least 24 characters via --token or COVE_PMV_TOKEN")
    TOKEN = args.token
    renderer_name()
    cleanup_uploads()

    def prepare_runtime():
        prepare_dependencies()
        if renderer_name() == "ffmpeg":
            health()

    threading.Thread(target=prepare_runtime, daemon=True).start()
    if args.parent_pid:
        threading.Thread(target=watch_parent, args=(args.parent_pid,), daemon=True).start()
    CompanionHTTPServer((args.host, args.port), Handler).serve_forever()
