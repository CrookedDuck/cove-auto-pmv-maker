"""Shared renderer contract. Times in Clip remain in seconds until assembly."""
import os
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event

from engine import Clip


@dataclass
class RenderRequest:
    clips: list[Clip]
    audio_path: str
    output_path: str
    width: int
    height: int
    fps: int
    options: dict
    work_dir: Path
    cancel: Event
    progress: Callable[[float, str], None]
    project_folder: str = ""
    require_validation: bool = True
    media_dir: Path | None = None
    duration: float | None = None
    transitions: list[dict] = field(default_factory=list)
    playback_rates: dict[int, float] = field(default_factory=dict)
    log: Callable[[str], None] = print


class Renderer(ABC):
    name: str
    supports_drp = False

    @abstractmethod
    def render(self, request: RenderRequest) -> dict:
        """Write the video and return renderer-specific receipt fields."""


def renderer_name():
    name = os.environ.get("PMV_RENDERER", "resolve" if os.name == "nt" else "ffmpeg").strip().lower()
    if name not in ("ffmpeg", "resolve"):
        raise ValueError("PMV_RENDERER must be ffmpeg or resolve")
    return name


def get_renderer():
    if renderer_name() == "resolve":
        from .resolve import ResolveRenderer
        return ResolveRenderer()
    from .ffmpeg import FfmpegRenderer
    return FfmpegRenderer()
