"""Resolve renderer subprocess boundary."""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path

from .base import Renderer


class ResolveRenderer(Renderer):
    name = "resolve"
    supports_drp = True

    def render(self, request):
        run_resolve_worker(request.clips, request.audio_path, request.output_path,
                           request.width, request.height, request.fps, request.options,
                           request.project_folder, request.cancel, request.progress,
                           request.work_dir, require_validation=request.require_validation,
                           media_dir=request.media_dir)
        return {}


def run_resolve_worker(clips, audio_path, output_path, width, height, fps, options, project_folder,
                       cancelled, progress, temp, require_validation=True, worker_script=None, media_dir=None):
    """Keep HTTP polling alive while Resolve makes long native scripting calls."""
    spec_path = Path(temp) / "resolve-worker.json"
    cancel_path = Path(temp) / "resolve-worker.cancel"
    spec_path.write_text(json.dumps({"clips": [asdict(clip) for clip in clips], "audioPath": audio_path,
                                     "outputPath": output_path, "width": width, "height": height, "fps": fps,
                                     "options": options, "projectFolder": project_folder,
                                     "mediaDir": str(media_dir) if media_dir else None,
                                     "cancelPath": str(cancel_path), "requireValidation": require_validation}),
                         encoding="utf-8")
    script = Path(worker_script or Path(__file__).resolve().parents[1] / "render_worker.py")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen([sys.executable, str(script), str(spec_path)], cwd=str(script.parent),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               encoding="utf-8", errors="replace", bufsize=1, creationflags=flags)
    lines = queue.Queue()
    errors = deque(maxlen=40)

    def read_output(stream, kind):
        for line in stream:
            lines.put((kind, line.rstrip()))
        lines.put((kind, None))

    readers = [threading.Thread(target=read_output, args=(process.stdout, "progress"), daemon=True),
               threading.Thread(target=read_output, args=(process.stderr, "error"), daemon=True)]
    for reader in readers:
        reader.start()
    finished_streams = set()
    last_update = time.monotonic()
    last_progress = 52.2
    last_message = "Importing media into Resolve"
    cancel_started = None
    try:
        while process.poll() is None or len(finished_streams) < 2 or not lines.empty():
            if cancelled.is_set() and cancel_started is None:
                cancel_path.touch()
                cancel_started = time.monotonic()
            if cancel_started is not None and process.poll() is None and time.monotonic() - cancel_started > 10:
                process.kill()
            try:
                kind, line = lines.get(timeout=0.5)
            except queue.Empty:
                if process.poll() is None and time.monotonic() - last_update >= 30:
                    progress(last_progress, f"Resolve worker active; last step: {last_message}")
                    last_update = time.monotonic()
                continue
            if line is None:
                finished_streams.add(kind)
            elif kind == "error":
                errors.append(line)
            else:
                try:
                    event = json.loads(line)
                    last_message = str(event["message"])
                    last_progress = float(event["progress"])
                    progress(last_progress, last_message)
                    last_update = time.monotonic()
                except (ValueError, KeyError, TypeError):
                    errors.append(line)
        code = process.wait()
        if cancelled.is_set() or code == 2:
            raise InterruptedError("Resolve render cancelled")
        if code:
            detail = next((line for line in reversed(errors) if line.strip()), "No worker error details were returned")
            raise RuntimeError(f"Resolve worker exited with code {code}: " + detail[:3000])
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        for reader in readers:
            reader.join(timeout=1)
        process.stdout.close()
        process.stderr.close()


