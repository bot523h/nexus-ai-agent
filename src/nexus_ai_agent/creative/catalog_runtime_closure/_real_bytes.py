"""Real-byte media helpers shared by the portrait and scene runtime executors.

Everything here is deterministic and dependency-light: a complete 8-bit PNG
encoder/decoder written on top of ``zlib`` (so a pipeline result is a *real*
PNG byte stream that any decoder can open), mask morphology, and the scalar
invariants the executors verify before and after every operation (biometric
identity correlation, skin chromophore absorbance, pore-frequency energy).
"""

from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import dataclass
from typing import Final

import numpy as np

__all__ = [
    "PNG_SIGNATURE",
    "PngError",
    "Region",
    "dilate_mask",
    "ellipse_mask",
    "encode_png",
    "decode_png",
    "freeze_array",
    "high_frequency_energy",
    "identity_correlation",
    "illumination_invariant_identity",
    "luminance",
    "pearson",
    "rect_mask",
    "relative_luminance_mean",
    "skin_absorbance",
    "to_float01",
    "to_uint8",
    "uint8_png_sha256",
]

PNG_SIGNATURE: Final[bytes] = b"\x89PNG\r\n\x1a\n"


class PngError(ValueError):
    """The PNG byte stream is malformed or uses an unsupported layout."""


# --------------------------------------------------------------------------- #
# Array discipline
# --------------------------------------------------------------------------- #


def freeze_array(arr: np.ndarray) -> np.ndarray:
    """Return a read-only ``float32`` view so frozen dataclasses stay frozen."""
    frozen = np.ascontiguousarray(arr, dtype=np.float32).copy()
    frozen.flags.writeable = False
    return frozen


def to_float01(rgb_u8: np.ndarray) -> np.ndarray:
    arr = np.asarray(rgb_u8)
    if arr.dtype != np.uint8:
        raise PngError("to_float01 expects a uint8 array")
    return arr.astype(np.float32) / np.float32(255.0)


def to_uint8(img: np.ndarray) -> np.ndarray:
    arr = np.asarray(img, dtype=np.float32)
    if arr.ndim != 3 or arr.shape[2] < 3:
        raise PngError(f"expected an (H, W, >=3) image, got {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise PngError("image contains NaN/Inf")
    return np.clip(np.round(arr[..., :3] * 255.0), 0.0, 255.0).astype(np.uint8)


def luminance(img: np.ndarray) -> np.ndarray:
    """Rec. 709 relative luminance of a float ``[0, 1]`` RGB image."""
    arr = np.asarray(img, dtype=np.float32)
    out: np.ndarray = (
        np.float32(0.2126) * arr[..., 0]
        + np.float32(0.7152) * arr[..., 1]
        + np.float32(0.0722) * arr[..., 2]
    )
    return out


def relative_luminance_mean(img: np.ndarray, mask: np.ndarray | None = None) -> float:
    lum = luminance(img)
    if mask is None:
        return float(lum.mean())
    m = np.asarray(mask, dtype=np.float32) > 0.5
    return float(lum[m].mean()) if m.any() else float(lum.mean())


def pearson(a: np.ndarray, b: np.ndarray) -> float:
    x = np.asarray(a, dtype=np.float64).ravel()
    y = np.asarray(b, dtype=np.float64).ravel()
    if x.size < 2:
        return 1.0
    xc = x - x.mean()
    yc = y - y.mean()
    denom = float(np.sqrt((xc * xc).sum() * (yc * yc).sum()))
    if denom <= 1e-12:
        return 1.0
    return float((xc * yc).sum() / denom)


def _block_mean(arr: np.ndarray, cells: int) -> np.ndarray:
    h, w = arr.shape[:2]
    ys = np.linspace(0, h, cells + 1).astype(int)
    xs = np.linspace(0, w, cells + 1).astype(int)
    out = np.zeros((cells, cells), dtype=np.float64)
    for i in range(cells):
        for j in range(cells):
            out[i, j] = arr[ys[i] : ys[i + 1], xs[j] : xs[j + 1]].mean()
    return out


def identity_correlation(before: np.ndarray, after: np.ndarray, *, cells: int = 8) -> float:
    """Biometric-identity proxy: Pearson correlation of block-mean luminance."""
    return pearson(_block_mean(luminance(before), cells), _block_mean(luminance(after), cells))


def illumination_invariant_identity(
    before: np.ndarray, after: np.ndarray, *, cells: int = 8, sigma: float = 12.0
) -> float:
    """Identity proxy robust to smooth re-lighting: retinex-normalised luminance.

    Each frame's luminance is divided by its own large-scale illumination
    estimate (a wide Gaussian), so a smooth change of light direction cancels
    and only the reflectance structure — the face itself — is correlated.
    """
    from nexus_ai_agent.creative.composition import portrait_imaging as _pi

    def normalised(img: np.ndarray) -> np.ndarray:
        lum = luminance(img)
        illumination = np.maximum(luminance(_pi.gaussian_blur(img, sigma)), 1e-3)
        out: np.ndarray = lum / illumination
        return out

    return pearson(_block_mean(normalised(before), cells), _block_mean(normalised(after), cells))


def high_frequency_energy(
    img: np.ndarray, mask: np.ndarray | None = None, *, sigma: float = 1.5
) -> float:
    """Mean squared laplacian-like residual (pore/micro-texture energy)."""
    from nexus_ai_agent.creative.composition import portrait_imaging as _pi

    arr = np.asarray(img, dtype=np.float32)
    lum = luminance(arr)
    residual = lum - luminance(_pi.gaussian_blur(arr, sigma))
    if mask is None:
        return float((residual * residual).mean())
    m = np.asarray(mask, dtype=np.float32) > 0.5
    return float((residual[m] ** 2).mean()) if m.any() else 0.0


def skin_absorbance(img: np.ndarray, mask: np.ndarray) -> tuple[float, float, float]:
    """Mean Beer–Lambert absorbance ``-ln(channel)`` over the skin mask.

    Melanin and haemoglobin absorbance ratios are what make a skin tone look
    like *that* skin tone; a retouch must move them far less than it moves
    luminance, otherwise the face has been re-pigmented.
    """
    arr = np.asarray(img, dtype=np.float32)
    m = np.asarray(mask, dtype=np.float32) > 0.5
    if not m.any():
        raise PngError("skin mask is empty")
    region = np.clip(arr[m], 1e-3, 1.0)
    logged = -np.log(region)
    return (float(logged[:, 0].mean()), float(logged[:, 1].mean()), float(logged[:, 2].mean()))


# --------------------------------------------------------------------------- #
# Mask morphology
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Region:
    """A named binary mask (``float32`` in ``{0, 1}``, read-only)."""

    name: str
    mask: np.ndarray


def ellipse_mask(
    shape: tuple[int, int], center: tuple[float, float], radii: tuple[float, float]
) -> np.ndarray:
    h, w = shape
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    cy, cx = center
    ry, rx = radii
    inside = ((ys - cy) / max(ry, 1e-6)) ** 2 + ((xs - cx) / max(rx, 1e-6)) ** 2 <= 1.0
    out: np.ndarray = inside.astype(np.float32)
    return out


def rect_mask(shape: tuple[int, int], origin: tuple[int, int], size: tuple[int, int]) -> np.ndarray:
    h, w = shape
    out = np.zeros((h, w), dtype=np.float32)
    x0, y0 = origin
    bw, bh = size
    out[max(0, y0) : max(0, y0 + bh), max(0, x0) : max(0, x0 + bw)] = 1.0
    return out


def dilate_mask(mask: np.ndarray, radius: int) -> np.ndarray:
    """Binary dilation with a square structuring element (radius may be 0)."""
    if radius < 0:
        raise ValueError("radius must be non-negative")
    m = (np.asarray(mask, dtype=np.float32) > 0.5).astype(np.float32)
    out = m.copy()
    h, w = m.shape
    for _ in range(radius):
        grown = out.copy()
        grown[1:, :] = np.maximum(grown[1:, :], out[:-1, :])
        grown[:-1, :] = np.maximum(grown[:-1, :], out[1:, :])
        grown[:, 1:] = np.maximum(grown[:, 1:], out[:, :-1])
        grown[:, :-1] = np.maximum(grown[:, :-1], out[:, 1:])
        out = grown
        if out.sum() >= h * w:
            break
    return out


def erode_mask(mask: np.ndarray, radius: int) -> np.ndarray:
    return 1.0 - dilate_mask(
        1.0 - (np.asarray(mask, dtype=np.float32) > 0.5).astype(np.float32), radius
    )


# --------------------------------------------------------------------------- #
# PNG codec (8-bit RGB/RGBA/gray, non-interlaced, all five scanline filters)
# --------------------------------------------------------------------------- #


def _chunk(tag: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + tag
        + body
        + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)
    )


def encode_png(rgb_u8: np.ndarray) -> bytes:
    """Encode an ``HxWx3`` uint8 array as a deterministic PNG (filter 0)."""
    arr = np.asarray(rgb_u8)
    if arr.dtype != np.uint8 or arr.ndim != 3 or arr.shape[2] != 3:
        raise PngError(f"encode_png expects uint8 (H, W, 3), got {arr.dtype} {arr.shape}")
    h, w = arr.shape[:2]
    raw = np.zeros((h, w * 3 + 1), dtype=np.uint8)
    raw[:, 1:] = arr.reshape(h, w * 3)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        PNG_SIGNATURE
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw.tobytes(), 9))
        + _chunk(b"IEND", b"")
    )


def uint8_png_sha256(rgb_u8: np.ndarray) -> tuple[bytes, str]:
    png = encode_png(rgb_u8)
    return png, hashlib.sha256(png).hexdigest()


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png(data: bytes | bytearray) -> np.ndarray:
    """Decode a PNG produced by :func:`encode_png` (or any 8-bit RGB/RGBA/gray PNG)."""
    if not isinstance(data, (bytes, bytearray)) or bytes(data[:8]) != PNG_SIGNATURE:
        raise PngError("not a PNG byte stream")
    blob = bytes(data)
    pos = 8
    ihdr: tuple[int, ...] | None = None
    idat: list[bytes] = []
    while pos + 8 <= len(blob):
        (length,) = struct.unpack(">I", blob[pos : pos + 4])
        tag = blob[pos + 4 : pos + 8]
        body = blob[pos + 8 : pos + 8 + length]
        if len(body) != length or pos + 12 + length > len(blob):
            raise PngError("PNG chunk is truncated")
        (crc,) = struct.unpack(">I", blob[pos + 8 + length : pos + 12 + length])
        if zlib.crc32(tag + body) & 0xFFFFFFFF != crc:
            raise PngError(f"PNG chunk {tag!r} CRC mismatch")
        pos += 12 + length
        if tag == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif tag == b"IDAT":
            idat.append(body)
        elif tag == b"IEND":
            break
    if ihdr is None or not idat:
        raise PngError("PNG is missing IHDR or IDAT")
    w, h, depth, ctype, compression, filter_method, interlace = ihdr
    if depth != 8 or compression != 0 or filter_method != 0 or interlace != 0:
        raise PngError("only 8-bit non-interlaced PNGs are supported")
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(ctype)
    if channels is None:
        raise PngError(f"unsupported PNG colour type {ctype}")
    raw = zlib.decompress(b"".join(idat))
    stride = w * channels
    if len(raw) != (stride + 1) * h:
        raise PngError("PNG scanline data has the wrong length")
    out = np.zeros((h, stride), dtype=np.uint8)
    prev = np.zeros(stride, dtype=np.int32)
    for y in range(h):
        base = y * (stride + 1)
        ftype = raw[base]
        line = np.frombuffer(raw[base + 1 : base + 1 + stride], dtype=np.uint8).astype(np.int32)
        if ftype == 0:
            rec = line
        elif ftype == 1:
            rec = line.copy()
            for i in range(channels, stride):
                rec[i] = (rec[i] + rec[i - channels]) & 0xFF
        elif ftype == 2:
            rec = (line + prev) & 0xFF
        elif ftype == 3:
            rec = line.copy()
            for i in range(stride):
                left = int(rec[i - channels]) if i >= channels else 0
                rec[i] = (rec[i] + ((left + int(prev[i])) >> 1)) & 0xFF
        elif ftype == 4:
            rec = line.copy()
            for i in range(stride):
                a = int(rec[i - channels]) if i >= channels else 0
                b = int(prev[i])
                c = int(prev[i - channels]) if i >= channels else 0
                rec[i] = (rec[i] + _paeth(a, b, c)) & 0xFF
        else:
            raise PngError(f"unknown PNG scanline filter {ftype}")
        out[y] = rec.astype(np.uint8)
        prev = out[y].astype(np.int32)
    img: np.ndarray = out.reshape(h, w, channels)
    if channels == 1:
        img = np.repeat(img, 3, axis=2)
    elif channels == 2:
        img = np.repeat(img[..., :1], 3, axis=2)
    elif channels == 4:
        img = np.ascontiguousarray(img[..., :3])
    return np.ascontiguousarray(img)
