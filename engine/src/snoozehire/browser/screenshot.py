"""Model-facing screenshots: small JPEGs for ``observe_screenshot`` (S3, SEC1).

The gated session takes the capture (pinned pages only, secret fields and other sites'
frames masked); this module only shrinks it so one image stays cheap for the model:
at most :data:`MAX_WIDTH` x :data:`MAX_HEIGHT` pixels and about :data:`MAX_BYTES`.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image

__all__ = ["MAX_BYTES", "MAX_HEIGHT", "MAX_WIDTH", "POINT_JS", "Shot", "shrink"]

MAX_WIDTH = 1280
MAX_HEIGHT = 1568
"""The model's own size limit for an image's long edge; anything larger is scaled down
on its side anyway, so the engine never sends it."""

MAX_BYTES = 300_000
_QUALITIES = (70, 55, 40, 30)
_SMALLEST_WIDTH = 320

POINT_JS = """([x, y]) => {
  if (x < 0 || y < 0 || x >= window.innerWidth || y >= window.innerHeight) return null;
  let el = document.elementFromPoint(x, y);
  for (let i = 0; el && el.shadowRoot && i < 20; i++) {
    const inner = el.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === el) break;
    el = inner;
  }
  return el;
}"""
"""The deepest element at a viewport point (through open shadow roots), or null."""


@dataclass(frozen=True)
class Shot:
    """A shrunk JPEG and how it maps to the page: ``scale`` is image px per CSS px."""

    data: bytes
    width: int
    height: int
    scale: float


def _encode(image: Image.Image, quality: int) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue()


def shrink(raw: bytes) -> Shot:
    """Re-encode a capture taken at CSS scale as a JPEG within the size limits; the
    returned ``scale`` converts image pixels back to CSS (page) pixels."""
    with Image.open(io.BytesIO(raw)) as opened:
        image = opened.convert("RGB")
    source_width = image.width
    factor = min(1.0, MAX_WIDTH / image.width, MAX_HEIGHT / image.height)
    while True:
        size = (max(1, round(image.width * factor)), max(1, round(image.height * factor)))
        scaled = image if size == image.size else image.resize(size, Image.Resampling.LANCZOS)
        data = b""
        for quality in _QUALITIES:
            data = _encode(scaled, quality)
            if len(data) <= MAX_BYTES:
                return Shot(data, scaled.width, scaled.height, scaled.width / source_width)
        if scaled.width <= _SMALLEST_WIDTH:
            return Shot(data, scaled.width, scaled.height, scaled.width / source_width)
        factor *= 0.75
