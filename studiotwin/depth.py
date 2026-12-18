"""Linear depth filtering and grayscale16 PNG output without display transforms."""

from __future__ import annotations

from array import array
import math
from pathlib import Path
import struct
import sys
import zlib


def valid_depth(value: float, *, engine: str, version: tuple,
                clip_end: float) -> bool:
    # Both engines use 1e10 for empty pixels except Eevee 5.1, which uses the
    # camera far clip (with float32 rounding). Do not threshold perspective
    # radial distances against the far clipping plane.
    if not math.isfinite(value) or value <= 0 or value >= 1e10:
        return False
    return not (engine == 'BLENDER_EEVEE' and version[:2] == (5, 1)
                and math.isclose(value, clip_end, rel_tol=1e-5, abs_tol=1e-5))


def write_gray16(path: Path, values: array, width: int, height: int,
                 low: float, high: float) -> None:
    """Write filtered depth as grayscale16: invalid=0, valid near/far=1/65535.

    Renderer-specific background samples must first be filtered to NaN by the
    capture reader. Nonfinite and nonpositive samples are always invalid here.
    """
    if len(values) != width * height or width <= 0 or height <= 0:
        raise ValueError("Depth pixel count does not match dimensions")
    if not math.isfinite(low) or not math.isfinite(high) or low < 0 or high < low:
        raise ValueError("Depth range must be finite, nonnegative and ordered")
    span = high - low
    pixels = array('H', (0 if not math.isfinite(v) or v <= 0 else
        1 if span == 0 else
        1 + round(min(1.0, max(0.0, (v-low)/span)) * 65534)
        for v in values))
    if sys.byteorder == 'little':
        pixels.byteswap()
    raw = pixels.tobytes()
    compressor = zlib.compressobj()
    compressed = bytearray()
    stride = width * 2
    for offset in range(len(raw)-stride, -1, -stride):
        compressed.extend(compressor.compress(b'\0' + raw[offset:offset+stride]))
    compressed.extend(compressor.flush())
    def chunk(kind, payload):
        return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind+payload))
    temporary = path.with_suffix('.png.tmp')
    with temporary.open('wb') as output:
        output.write(b'\x89PNG\r\n\x1a\n')
        output.write(chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 16, 0, 0, 0, 0)))
        output.write(chunk(b'IDAT', compressed))
        output.write(chunk(b'IEND', b''))
    temporary.replace(path)
