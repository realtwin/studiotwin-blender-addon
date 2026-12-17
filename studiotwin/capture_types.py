"""Blender-independent types for the planned local capture API.

These types validate requests and describe timing. They do not render, write
files, inspect Blender, or register cloud assets.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
import math
from pathlib import Path
from typing import Any


def _integer(value: int, name: str, *, positive: bool = False) -> None:
    if type(value) is not int or (positive and value <= 0):
        raise ValueError(f"{name} must be {'a positive' if positive else 'an'} integer")


@dataclass(frozen=True)
class FrameRange:
    """Inclusive source bounds, sampled on the start + index * step grid."""

    start: int
    end: int
    step: int = 1

    def __post_init__(self) -> None:
        _integer(self.start, "start")
        _integer(self.end, "end")
        _integer(self.step, "step", positive=True)
        if self.end < self.start:
            raise ValueError("end must be greater than or equal to start")

    @property
    def count(self) -> int:
        return (self.end - self.start) // self.step + 1

    def source_frame(self, output_index: int) -> int:
        _integer(output_index, "output_index")
        if not 0 <= output_index < self.count:
            raise ValueError("output_index is outside the capture range")
        return self.start + output_index * self.step


@dataclass(frozen=True)
class FrameRate:
    numerator: int
    denominator: int = 1

    def __post_init__(self) -> None:
        _integer(self.numerator, "numerator", positive=True)
        _integer(self.denominator, "denominator", positive=True)
        rate = Fraction(self.numerator, self.denominator)
        if max(rate.numerator, rate.denominator) > 2**53 - 1:
            raise ValueError("frame rate exceeds the backend's exact integer range")
        object.__setattr__(self, "numerator", rate.numerator)
        object.__setattr__(self, "denominator", rate.denominator)

    @classmethod
    def from_blender(cls, fps: int, fps_base: float | str) -> FrameRate:
        _integer(fps, "fps", positive=True)
        if isinstance(fps_base, bool):
            raise ValueError("fps_base must be finite and positive")
        try:
            # Represent Blender's stored rate with bounded rational precision;
            # do not snap it to a standard broadcast rate.
            base = float(fps_base)
            if not math.isfinite(base) or base <= 0:
                raise ValueError
            rate = (Fraction(fps, 1) / Fraction(str(fps_base))).limit_denominator(1_000_000)
        except (ValueError, TypeError, ZeroDivisionError, OverflowError) as exc:
            raise ValueError("fps_base must be finite and positive") from exc
        return cls(rate.numerator, rate.denominator)

    def sampled(self, step: int) -> FrameRate:
        _integer(step, "step", positive=True)
        return FrameRate(self.numerator, self.denominator * step)

    def to_dict(self) -> dict[str, int | float]:
        return {"numerator": self.numerator, "denominator": self.denominator,
                "value": self.numerator / self.denominator}


@dataclass(frozen=True)
class CaptureRequest:
    scene_name: str
    camera_name: str
    frames: FrameRange
    output_root: str
    name: str
    include_depth: bool = False

    def __post_init__(self) -> None:
        for label in ("scene_name", "camera_name", "name"):
            value = getattr(self, label)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{label} must be a nonempty string")
        if not isinstance(self.frames, FrameRange):
            raise ValueError("frames must be a FrameRange")
        if not isinstance(self.output_root, str) or not Path(self.output_root).is_absolute():
            raise ValueError("output_root must be an absolute local path")
        if type(self.include_depth) is not bool:
            raise ValueError("include_depth must be a boolean")


class CaptureState(str, Enum):
    QUEUED = "queued"
    CAPTURING = "capturing"
    NORMALIZING = "normalizing"
    COMPLETE = "complete"
    CANCELLED = "cancelled"
    ERROR = "error"


def sequence_metadata(*, name: str, frame_rate: FrameRate, frame_count: int,
                      width: int, height: int,
                      depth_range: tuple[float, float] | None = None) -> dict[str, Any]:
    """Build portable metadata; completed-file validation belongs to packaging."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a nonempty string")
    if not isinstance(frame_rate, FrameRate):
        raise ValueError("frame_rate must be a FrameRate")
    for label, value in (("frame_count", frame_count), ("width", width), ("height", height)):
        _integer(value, label, positive=True)
    if frame_count > 1_000_000:
        raise ValueError("frame_count exceeds the six-digit filename capacity")
    result = {
        "schemaVersion": 1, "type": "image_sequence", "name": name,
        "frameRate": frame_rate.to_dict(), "frameCount": frame_count,
        "width": width, "height": height,
        "colorSequence": {"folder": "rgb", "nameTemplate": "frame_######.png"},
    }
    if depth_range is not None:
        low, high = depth_range
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) for v in (low, high)) or low < 0 or high < low:
            raise ValueError("depth_range must be finite, nonnegative and ordered")
        result["depthSequence"] = {
            "folder": "depth", "nameTemplate": "frame_######.png", "bitDepth": 16,
            "normalization": "capture_min_max", "minDepthWorldUnits": low,
            "maxDepthWorldUnits": high, "nearValue": 1, "farValue": 65535,
        }
    return result
