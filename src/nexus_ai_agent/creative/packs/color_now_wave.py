"""The three ``NOW``-wave L0 color operations, on real 24-bit RGB PNG bytes.

These are the operations the catalogue lists as design-only (``L0``) and that
this wave makes *executable and measurable*:

* ``color.white_balance`` — scene-referred chromatic adaptation (Bradford /
  von Kries) between two correlated colour temperatures;
* ``color.hdr_tonemap`` — luminance-preserving BT.2390-style EETF roll-off from
  an HDR peak to SDR;
* ``color.deband_denoise`` — edge-preserving bilateral filtering plus
  deterministic TPDF/Bayer dither to kill 8-bit banding.

Design constraints, all deliberate:

* **No GPU, no model, no external binary.** The PNG codec is implemented over
  ``zlib`` + ``struct`` (the same codec the artifact verifier reads back), so the
  operations run identically on a CI runner and on an operator's laptop.
* **Deterministic.** Every operation is a pure function of the pixel buffer and
  its parameters; the dither is a fixed function of ``(x, y)``.
* **Exact IEC 61966-2-1 transfer functions** — the sRGB decode/encode is the
  piecewise standard, not a gamma-2.2 approximation.
* **Fail closed on bad parameters.** NaN/Inf/out-of-range input is refused with
  a typed :class:`ColorParameterError` before a single pixel is touched, and the
  output is written with ``O_NOFOLLOW`` + ``fsync`` + ``os.replace`` so a
  half-written PNG can never appear at the destination path (Invariant 14).
* **Every run returns measured evidence**, not a claim: input/output SHA-256,
  pixel geometry, and the operation's own quality metrics (achromatic residual,
  dynamic-range compression, PSNR, banding-gradient variance), so the L4
  certifier has numbers to gate on rather than a boolean.

Why this module is allowed ``os``/``zlib``/``struct`` while the rest of the pack
substrate is not: it is a *media codec*, and both the descriptor-relative
no-follow write and the deflate stream are exactly what a codec needs.  The
exception is declared (and narrowed) in
``tests/architecture/test_pack_manifest_is_data_only.py`` next to the existing
``signing.py`` exception; no process, socket or shell primitive is imported.
"""

from __future__ import annotations

import binascii
import math
import os
import struct
import zlib
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

__all__ = [
    "ColorOperationError",
    "ColorOperationResult",
    "ColorParameterError",
    "bradford_adaptation_matrix",
    "dither_offset",
    "encode_png",
    "srgb_decode",
    "srgb_encode",
    "tonemap_luminance",
    "bilateral_filter",
    "PngImage",
    "OPERATION_DEBAND_DENOISE",
    "OPERATION_HDR_TONEMAP",
    "OPERATION_WHITE_BALANCE",
    "NOW_COLOR_OPERATIONS",
    "execute_deband_denoise",
    "execute_hdr_tonemap",
    "execute_white_balance",
    "lab_chroma",
    "neutral_residual",
    "read_png",
    "write_png",
]

#: Operation identifiers (mirrors of the product catalogue rows).
OPERATION_WHITE_BALANCE = "color.white_balance"
OPERATION_HDR_TONEMAP = "color.hdr_tonemap"
OPERATION_DEBAND_DENOISE = "color.deband_denoise"

#: The three ``NOW`` operations, in certification order.
NOW_COLOR_OPERATIONS: tuple[str, ...] = (
    OPERATION_WHITE_BALANCE,
    OPERATION_HDR_TONEMAP,
    OPERATION_DEBAND_DENOISE,
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

#: ICC-style fixed matrices (IEC 61966-2-1 / BT.709 primaries, D65 white).
_SRGB_TO_XYZ: tuple[tuple[float, float, float], ...] = (
    (0.4124564, 0.3575761, 0.1804375),
    (0.2126729, 0.7151522, 0.0721750),
    (0.0193339, 0.1191920, 0.9503041),
)
_XYZ_TO_SRGB: tuple[tuple[float, float, float], ...] = (
    (3.2404542, -1.5371385, -0.4985314),
    (-0.9692660, 1.8760108, 0.0415560),
    (0.0556434, -0.2040259, 1.0572252),
)
#: Bradford cone-response matrix and its inverse (the adaptation authority).
_BRADFORD: tuple[tuple[float, float, float], ...] = (
    (0.8951, 0.2664, -0.1614),
    (-0.7502, 1.7135, 0.0367),
    (0.0389, -0.0685, 1.0296),
)
_BRADFORD_INVERSE: tuple[tuple[float, float, float], ...] = (
    (0.9869929, -0.1470543, 0.1599627),
    (0.4323053, 0.5183603, 0.0492912),
    (-0.0085287, 0.0400428, 0.9684867),
)

#: ITU-R BT.2100 luminance coefficients used by the tonemapper.
_BT2100_LUMA = (0.2627, 0.6780, 0.0593)

#: The 4x4 Bayer threshold matrix, normalized to [-0.5, 0.5) — the ordered half
#: of the dither; the TPDF half breaks the residual periodicity.
_BAYER_4 = (
    (0, 8, 2, 10),
    (12, 4, 14, 6),
    (3, 11, 1, 9),
    (15, 7, 13, 5),
)


class ColorOperationError(RuntimeError):
    """A color operation could not produce a verified artifact."""


class ColorParameterError(ValueError):
    """A parameter was NaN, infinite, or outside its declared range."""


# --------------------------------------------------------------------------- #
# Parameters
# --------------------------------------------------------------------------- #
def _number(name: str, value: float, low: float, high: float, *, open_low: bool = False) -> float:
    """Validate one finite parameter against an inclusive (or open) range."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ColorParameterError(f"{name} must be a real number, got {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ColorParameterError(f"{name} must be finite, got {number!r}")
    if open_low:
        if not (number > low and number <= high):
            raise ColorParameterError(f"{name} must be in ({low}, {high}], got {number!r}")
    elif not (low <= number <= high):
        raise ColorParameterError(f"{name} must be in [{low}, {high}], got {number!r}")
    return number


def _exact_fraction(name: str, value: float) -> str:
    """Render a parameter as an exact rational (Invariant 15: no float in evidence)."""
    fraction = Fraction(value).limit_denominator(1_000_000)
    return f"{fraction.numerator}/{fraction.denominator}"


# --------------------------------------------------------------------------- #
# PNG codec (8-bit, colour type 2/6, no interlace)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PngImage:
    """An 8-bit RGB raster, row-major, three bytes per pixel."""

    width: int
    height: int
    pixels: bytes

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ColorOperationError("a PNG raster needs a positive width and height")
        if len(self.pixels) != self.width * self.height * 3:
            raise ColorOperationError("pixel buffer length does not match the geometry")

    def to_rows(self) -> list[bytes]:
        """Split the raster into rows (each ``width * 3`` bytes)."""
        stride = self.width * 3
        return [self.pixels[index : index + stride] for index in range(0, len(self.pixels), stride)]


def _paeth(a: int, b: int, c: int) -> int:
    prediction = a + b - c
    pa, pb, pc = abs(prediction - a), abs(prediction - b), abs(prediction - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter(raw: bytes, *, width: int, height: int, bpp: int) -> bytes:
    """Reverse the five PNG scanline filters into a packed RGB buffer."""
    stride = width * bpp
    expected = height * (stride + 1)
    if len(raw) < expected:
        raise ColorOperationError("PNG image data is truncated")
    out = bytearray(height * stride)
    previous = bytearray(stride)
    offset = 0
    for row in range(height):
        filter_type = raw[offset]
        offset += 1
        line = bytearray(raw[offset : offset + stride])
        offset += stride
        if filter_type == 0:
            pass
        elif filter_type == 1:
            for index in range(bpp, stride):
                line[index] = (line[index] + line[index - bpp]) & 0xFF
        elif filter_type == 2:
            for index in range(stride):
                line[index] = (line[index] + previous[index]) & 0xFF
        elif filter_type == 3:
            for index in range(stride):
                left = line[index - bpp] if index >= bpp else 0
                line[index] = (line[index] + ((left + previous[index]) >> 1)) & 0xFF
        elif filter_type == 4:
            for index in range(stride):
                left = line[index - bpp] if index >= bpp else 0
                upper_left = previous[index - bpp] if index >= bpp else 0
                line[index] = (line[index] + _paeth(left, previous[index], upper_left)) & 0xFF
        else:  # pragma: no cover - defensive: an unknown filter cannot decode
            raise ColorOperationError(f"unknown PNG filter type {filter_type}")
        out[row * stride : (row + 1) * stride] = line
        previous = line
    return bytes(out)


def read_png(path: str | Path) -> PngImage:
    """Decode an 8-bit RGB/RGBA, non-interlaced PNG into an RGB raster."""
    data = Path(path).read_bytes()
    if not data.startswith(_PNG_SIGNATURE):
        raise ColorOperationError(f"not a PNG file: {path}")
    offset = len(_PNG_SIGNATURE)
    header: tuple[int, int, int, int, int] | None = None
    idat = bytearray()
    while offset < len(data):
        (length,) = struct.unpack(">I", data[offset : offset + 4])
        kind = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        offset += 12 + length
        if kind == b"IHDR":
            width, height, depth, colour, _compression, _filter, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            if depth != 8 or colour not in (2, 6) or interlace != 0:
                raise ColorOperationError(
                    "only 8-bit RGB/RGBA non-interlaced PNG is supported "
                    f"(got depth={depth}, colour={colour}, interlace={interlace})"
                )
            header = (width, height, depth, colour, interlace)
        elif kind == b"IDAT":
            idat.extend(payload)
        elif kind == b"IEND":
            break
    if header is None:
        raise ColorOperationError("PNG has no IHDR chunk")
    width, height, _depth, colour, _interlace = header
    bpp = 3 if colour == 2 else 4
    raw = zlib.decompress(bytes(idat))
    packed = _unfilter(raw, width=width, height=height, bpp=bpp)
    if bpp == 3:
        return PngImage(width=width, height=height, pixels=packed)
    rgb = bytearray(width * height * 3)
    for pixel in range(width * height):
        source = pixel * 4
        target = pixel * 3
        rgb[target : target + 3] = packed[source : source + 3]
    return PngImage(width=width, height=height, pixels=bytes(rgb))


def _chunk(kind: bytes, payload: bytes) -> bytes:
    """Assemble one PNG chunk with its CRC-32."""
    crc = binascii.crc32(kind + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def encode_png(image: PngImage) -> bytes:
    """Encode an RGB raster as a deterministic 8-bit PNG (filter type 0)."""
    rows = b"".join(b"\x00" + row for row in image.to_rows())
    header = struct.pack(">IIBBBBB", image.width, image.height, 8, 2, 0, 0, 0)
    return (
        _PNG_SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(rows, 9))
        + _chunk(b"IEND", b"")
    )


def _atomic_write(path: Path, payload: bytes) -> None:
    """Write ``payload`` via ``O_NOFOLLOW`` + ``fsync`` + ``os.replace``.

    A symlinked destination is refused *before* the rename: ``os.replace`` would
    silently replace the link (or, with a different call, redirect the write
    through it), so the check has to happen while the bytes are still staged.
    """
    destination = Path(path)
    if destination.is_symlink():
        raise ColorOperationError(f"refusing to write through a symlink: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".partial")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, destination)


def write_png(path: str | Path, image: PngImage) -> None:
    """Atomically write ``image`` as a PNG at ``path``."""
    _atomic_write(Path(path), encode_png(image))


# --------------------------------------------------------------------------- #
# Colour science
# --------------------------------------------------------------------------- #
def srgb_decode(value: float) -> float:
    """IEC 61966-2-1 inverse transfer function (8-bit code value -> linear)."""
    if value <= 0.04045:
        return value / 12.92
    return ((value + 0.055) / 1.055) ** 2.4


def srgb_encode(value: float) -> float:
    """IEC 61966-2-1 transfer function (linear -> display value)."""
    if value <= 0.0031308:
        return value * 12.92
    return 1.055 * (value ** (1.0 / 2.4)) - 0.055


_SRGB_LUT: tuple[float, ...] = tuple(srgb_decode(index / 255.0) for index in range(256))


def _planckian_xy(kelvin: float) -> tuple[float, float]:
    """Planckian-locus chromaticity (Kim et al. cubic fit, 1667 K..25000 K)."""
    temperature = min(max(kelvin, 1667.0), 25000.0)
    if temperature <= 4000.0:
        x = (
            -0.2661239e9 / temperature**3
            - 0.2343589e6 / temperature**2
            + 0.8776956e3 / temperature
            + 0.179910
        )
    else:
        x = (
            -3.0258469e9 / temperature**3
            + 2.1070379e6 / temperature**2
            + 0.2226347e3 / temperature
            + 0.240390
        )
    if temperature <= 2222.0:
        y = -1.1063814 * x**3 - 1.34811020 * x**2 + 2.18555832 * x - 0.20219683
    elif temperature <= 4000.0:
        y = -0.9549476 * x**3 - 1.37418593 * x**2 + 2.09137015 * x - 0.16748867
    else:
        y = 3.0817580 * x**3 - 5.87338670 * x**2 + 3.75112997 * x - 0.37001483
    return x, y


def _xyz_white(kelvin: float) -> tuple[float, float, float]:
    """CIE XYZ (Y = 1) of the Planckian radiator at ``kelvin``."""
    x, y = _planckian_xy(kelvin)
    return (x / y, 1.0, (1.0 - x - y) / y)


def _matmul(
    left: tuple[tuple[float, float, float], ...],
    right: tuple[tuple[float, float, float], ...],
) -> tuple[tuple[float, float, float], ...]:
    rows: list[tuple[float, float, float]] = []
    for row in left:
        rows.append(
            (
                row[0] * right[0][0] + row[1] * right[1][0] + row[2] * right[2][0],
                row[0] * right[0][1] + row[1] * right[1][1] + row[2] * right[2][1],
                row[0] * right[0][2] + row[1] * right[1][2] + row[2] * right[2][2],
            )
        )
    return (rows[0], rows[1], rows[2])


def _apply(
    matrix: tuple[tuple[float, float, float], ...],
    vector: tuple[float, float, float],
) -> tuple[float, float, float]:
    row0, row1, row2 = matrix
    return (
        row0[0] * vector[0] + row0[1] * vector[1] + row0[2] * vector[2],
        row1[0] * vector[0] + row1[1] * vector[1] + row1[2] * vector[2],
        row2[0] * vector[0] + row2[1] * vector[1] + row2[2] * vector[2],
    )


def bradford_adaptation_matrix(
    source_cct_kelvin: float,
    target_cct_kelvin: float,
    *,
    tint_offset: float = 0.0,
) -> tuple[tuple[float, float, float], ...]:
    """The 3x3 linear-RGB matrix of the Bradford von Kries adaptation."""
    source_lms = _apply(_BRADFORD, _xyz_white(source_cct_kelvin))
    target_lms = _apply(_BRADFORD, _xyz_white(target_cct_kelvin))
    if min(source_lms) <= 0.0 or min(target_lms) <= 0.0:
        raise ColorOperationError("chromaticity outside the cone-response domain")
    green_scale = (target_lms[1] / source_lms[1]) * (1.0 + 0.15 * tint_offset)
    scaling = (
        (target_lms[0] / source_lms[0], 0.0, 0.0),
        (0.0, green_scale, 0.0),
        (0.0, 0.0, target_lms[2] / source_lms[2]),
    )
    linear = _matmul(_matmul(_BRADFORD_INVERSE, scaling), _BRADFORD)
    return _matmul(_matmul(_XYZ_TO_SRGB, linear), _SRGB_TO_XYZ)


def lab_chroma(r8: float, g8: float, b8: float) -> float:
    """CIE L*a*b* chroma ``sqrt(a*^2 + b*^2)`` of an 8-bit sRGB triple (D65)."""
    linear = (_SRGB_LUT[int(r8)], _SRGB_LUT[int(g8)], _SRGB_LUT[int(b8)])
    xyz = _apply(_SRGB_TO_XYZ, linear)
    white = _apply(_SRGB_TO_XYZ, (1.0, 1.0, 1.0))

    def _f(ratio: float) -> float:
        if ratio > 216.0 / 24389.0:
            return ratio ** (1.0 / 3.0)
        return (841.0 / 108.0) * ratio + 4.0 / 29.0

    fx, fy, fz = (_f(xyz[index] / white[index]) for index in range(3))
    a_star = 500.0 * (fx - fy)
    b_star = 200.0 * (fy - fz)
    return math.sqrt(a_star * a_star + b_star * b_star)


# --------------------------------------------------------------------------- #
# Result
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ColorOperationResult:
    """The measured outcome of one color operation (evidence, not a claim)."""

    operation_id: str
    input_path: Path
    output_path: Path
    input_sha256: str
    output_sha256: str
    input_size_bytes: int
    output_size_bytes: int
    width: int
    height: int
    parameters: MappingProxyType
    metrics: MappingProxyType

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "input_path": str(self.input_path),
            "output_path": str(self.output_path),
            "input_sha256": self.input_sha256,
            "output_sha256": self.output_sha256,
            "input_size_bytes": self.input_size_bytes,
            "output_size_bytes": self.output_size_bytes,
            "width": self.width,
            "height": self.height,
            "parameters": dict(self.parameters),
            "metrics": dict(self.metrics),
        }


def _sha256(payload: bytes) -> str:
    import hashlib

    return hashlib.sha256(payload).hexdigest()


def _read_source(path: str | Path) -> tuple[PngImage, bytes]:
    raw = Path(path).read_bytes()
    return read_png(path), raw


def _finish(
    operation_id: str,
    input_path: Path,
    output_path: Path,
    input_bytes: bytes,
    image: PngImage,
    parameters: dict[str, Any],
    metrics: dict[str, float],
) -> ColorOperationResult:
    output_bytes = encode_png(image)
    _atomic_write(output_path, output_bytes)
    return ColorOperationResult(
        operation_id=operation_id,
        input_path=input_path,
        output_path=output_path,
        input_sha256=_sha256(input_bytes),
        output_sha256=_sha256(output_bytes),
        input_size_bytes=len(input_bytes),
        output_size_bytes=len(output_bytes),
        width=image.width,
        height=image.height,
        parameters=MappingProxyType(dict(parameters)),
        metrics=MappingProxyType(dict(metrics)),
    )


#: A pixel whose channel spread is within this code-value band is "intended to be
#: neutral" — the population a white balance is *measured* on.  Measuring the
#: whole frame instead would report the scene's colourfulness, not the balance.
_NEUTRAL_SPREAD = 12


def _mean_chroma(pixels: bytes) -> float:
    """Mean CIE-Lab chroma of the raster (achromatic residual of the frame)."""
    total = 0.0
    count = len(pixels) // 3
    for pixel in range(count):
        base = pixel * 3
        total += lab_chroma(pixels[base], pixels[base + 1], pixels[base + 2])
    return total / count if count else 0.0


#: The viewer/reference white the residual is judged against.
_D65_KELVIN = 6504.0

#: Output luminance at (or above) which a pixel counts as a crushed highlight.
_CRUSHED_LUMINANCE = 0.99


def neutral_residual(
    pixels: bytes,
    *,
    illuminant_kelvin: float = _D65_KELVIN,
    viewer_kelvin: float = _D65_KELVIN,
) -> float:
    """Mean CIE-Lab chroma of the *near-neutral* pixels, seen by a reference eye.

    This is the honest white-balance metric, and it needs the illuminant to be
    stated: the same grey card photographed under 4500 K and viewed as if it
    were D65 reads blue (a cast); rendered under its own illuminant it reads
    grey.  So the pixels are first adapted from ``illuminant_kelvin`` to
    ``viewer_kelvin`` — the adaptation is applied *before* the Lab conversion,
    because adapting in Lab would be a different (and wrong) operation.

    Colourful pixels are deliberately excluded: they carry the scene's colour,
    not the illuminant's cast.  Near-neutrality is therefore judged on the
    *captured* raster (a pixel with no scene colour), while the reported number
    is the chroma the pixel shows to the viewer after adaptation.

    **Stated limit.** When no pixel is near-neutral, the whole-frame mean chroma
    is returned instead — and that fallback makes the value invariant to
    ``illuminant_kelvin`` (the chroma of the raw codes is the same number under
    any illuminant).  A frame with no neutral reference therefore cannot
    distinguish a correct illuminant from a wrong one; the operation reports the
    cast it can measure rather than inventing a direction it cannot.
    """
    matrix = bradford_adaptation_matrix(illuminant_kelvin, viewer_kelvin)
    total = 0.0
    count = 0
    for pixel in range(len(pixels) // 3):
        base = pixel * 3
        red, green, blue = pixels[base], pixels[base + 1], pixels[base + 2]
        if max(red, green, blue) - min(red, green, blue) > _NEUTRAL_SPREAD:
            continue
        linear = (_SRGB_LUT[red], _SRGB_LUT[green], _SRGB_LUT[blue])
        adapted = _apply(matrix, linear)
        codes = tuple(round(min(max(value, 0.0), 1.0) * 255.0) for value in adapted)
        total += lab_chroma(codes[0], codes[1], codes[2])
        count += 1
    if count == 0:
        return _mean_chroma(pixels)
    return total / count


# --------------------------------------------------------------------------- #
# color.white_balance
# --------------------------------------------------------------------------- #
def execute_white_balance(
    input_path: str | Path,
    output_path: str | Path,
    *,
    source_cct_kelvin: float,
    target_cct_kelvin: float = 6504.0,
    tint_offset: float = 0.0,
) -> ColorOperationResult:
    """Adapt an image between two stated illuminants' reference whites.

    ``source_cct_kelvin`` is the illuminant the frame's pixels are *authored
    under*: the white point the encoder treated as neutral.  A grey card written
    with the 4500 K reference therefore reads cool on a D65 display, and after
    ``execute_white_balance(..., source_cct_kelvin=4500)`` it reads neutral —
    which is exactly what the reported achromatic-residual reduction measures.

    Pipeline: exact sRGB decode -> Bradford von Kries diagonal scaling in cone
    response (with the declared green-axis tint) -> scene-linear BT.709 RGB ->
    clamp -> sRGB re-encode -> atomic 8-bit PNG.
    """
    source_cct = _number("source_cct_kelvin", source_cct_kelvin, 1800.0, 25000.0)
    target_cct = _number("target_cct_kelvin", target_cct_kelvin, 1800.0, 25000.0)
    tint = _number("tint_offset", tint_offset, -1.0, 1.0)
    image, input_bytes = _read_source(input_path)
    matrix = bradford_adaptation_matrix(source_cct, target_cct, tint_offset=tint)

    out = bytearray(len(image.pixels))
    for pixel in range(image.width * image.height):
        base = pixel * 3
        adapted = _apply(
            matrix,
            (
                _SRGB_LUT[image.pixels[base]],
                _SRGB_LUT[image.pixels[base + 1]],
                _SRGB_LUT[image.pixels[base + 2]],
            ),
        )
        for channel in range(3):
            value = min(max(adapted[channel], 0.0), 1.0)
            out[base + channel] = int(srgb_encode(value) * 255.0 + 0.5)
    adapted_image = PngImage(width=image.width, height=image.height, pixels=bytes(out))

    residual_before = neutral_residual(
        image.pixels, illuminant_kelvin=source_cct, viewer_kelvin=_D65_KELVIN
    )
    residual_after = neutral_residual(
        adapted_image.pixels, illuminant_kelvin=target_cct, viewer_kelvin=_D65_KELVIN
    )
    metrics = {
        "achromatic_residual_before": residual_before,
        "achromatic_residual_after": residual_after,
        "achromatic_residual_reduction": residual_before - residual_after,
        "adaptation_gain_r": matrix[0][0],
        "adaptation_gain_g": matrix[1][1],
        "adaptation_gain_b": matrix[2][2],
        "pixels": float(image.width * image.height),
    }
    parameters = {
        "source_cct_kelvin": _exact_fraction("source_cct_kelvin", source_cct),
        "target_cct_kelvin": _exact_fraction("target_cct_kelvin", target_cct),
        "tint_offset": _exact_fraction("tint_offset", tint),
    }
    return _finish(
        OPERATION_WHITE_BALANCE,
        Path(input_path),
        Path(output_path),
        input_bytes,
        adapted_image,
        parameters,
        metrics,
    )


# --------------------------------------------------------------------------- #
# color.hdr_tonemap
# --------------------------------------------------------------------------- #
def tonemap_luminance(
    luminance: float,
    *,
    source_peak_nits: float,
    target_sdr_nits: float,
    knee_strength: float,
) -> float:
    """BT.2390-style extended-Reinhard EETF, normalized to the SDR display.

    ``luminance`` is the linear (0..1) frame luminance where 1.0 is the mastered
    peak.  The absolute value is ``L_in = luminance * L_peak``; the roll-off is

        L_scaled = knee * L_in / L_target
        L_out    = L_scaled * (1 + L_scaled / L_max^2) / (1 + L_scaled)
        output   = L_out / L_max              (L_max = L_peak / L_target)

    which is monotone, maps the peak to ``L_out/L_max`` and leaves the black
    point at zero, so no highlight is ever clipped to display white.
    """
    peak = source_peak_nits
    target = target_sdr_nits
    scaled = knee_strength * (luminance * peak) / target
    l_max = peak / target
    rolled = scaled * (1.0 + scaled / (l_max * l_max)) / (1.0 + scaled)
    return min(max(rolled / l_max, 0.0), 1.0)


def execute_hdr_tonemap(
    input_path: str | Path,
    output_path: str | Path,
    *,
    source_peak_nits: float = 1000.0,
    target_sdr_nits: float = 100.0,
    knee_strength: float = 1.0,
) -> ColorOperationResult:
    """Compress an HDR frame's dynamic range to SDR, preserving chromaticity."""
    peak = _number("source_peak_nits", source_peak_nits, 100.0, 10000.0)
    target = _number("target_sdr_nits", target_sdr_nits, 80.0, 300.0)
    knee = _number("knee_strength", knee_strength, 0.1, 5.0)
    image, input_bytes = _read_source(input_path)

    out = bytearray(len(image.pixels))
    max_in = 0.0
    max_out = 0.0
    for pixel in range(image.width * image.height):
        base = pixel * 3
        linear = (
            _SRGB_LUT[image.pixels[base]],
            _SRGB_LUT[image.pixels[base + 1]],
            _SRGB_LUT[image.pixels[base + 2]],
        )
        luminance = (
            _BT2100_LUMA[0] * linear[0] + _BT2100_LUMA[1] * linear[1] + _BT2100_LUMA[2] * linear[2]
        )
        mapped = tonemap_luminance(
            luminance,
            source_peak_nits=peak,
            target_sdr_nits=target,
            knee_strength=knee,
        )
        ratio = mapped / max(luminance, 1e-9)
        max_in = max(max_in, luminance)
        max_out = max(max_out, mapped)
        for channel in range(3):
            # Scale every channel by the luminance ratio: hue and saturation are
            # preserved, only the light level is mapped.
            value = min(max(linear[channel] * ratio, 0.0), 1.0)
            out[base + channel] = int(srgb_encode(value) * 255.0 + 0.5)
    tonemapped = PngImage(width=image.width, height=image.height, pixels=bytes(out))
    total_pixels = image.width * image.height
    # "Highlight clipping" is a property of the *artifact*: the share of output
    # pixels crushed to display white.  A faithful roll-off maps only the true
    # peak to 1.0, so a large fraction here means highlights were flattened
    # rather than compressed — exactly the failure the threshold guards against.
    crushed = 0
    for pixel in range(total_pixels):
        base = pixel * 3
        if (
            _BT2100_LUMA[0] * _SRGB_LUT[out[base]]
            + _BT2100_LUMA[1] * _SRGB_LUT[out[base + 1]]
            + _BT2100_LUMA[2] * _SRGB_LUT[out[base + 2]]
            >= _CRUSHED_LUMINANCE
        ):
            crushed += 1
    peak_in_nits = max(max_in, 1e-9) * peak
    peak_out_nits = max(max_out, 1e-9) * target
    metrics = {
        # How much of the mastered dynamic range the SDR render still carries:
        # 1.0 means no highlight compression at all, and a value well below 1.0
        # is the measurable roll-off (never a clipped, invented 0.0).
        "dynamic_range_compression_ratio": peak_out_nits / peak_in_nits,
        "peak_luminance_in": max_in,
        "peak_luminance_out": max_out,
        "peak_nits_in": peak_in_nits,
        "peak_nits_out": peak_out_nits,
        "highlight_clipping_fraction": crushed / float(total_pixels),
        "source_peak_nits": peak,
        "target_sdr_nits": target,
        "pixels": float(total_pixels),
    }
    parameters = {
        "source_peak_nits": _exact_fraction("source_peak_nits", peak),
        "target_sdr_nits": _exact_fraction("target_sdr_nits", target),
        "knee_strength": _exact_fraction("knee_strength", knee),
    }
    return _finish(
        OPERATION_HDR_TONEMAP,
        Path(input_path),
        Path(output_path),
        input_bytes,
        tonemapped,
        parameters,
        metrics,
    )


# --------------------------------------------------------------------------- #
# color.deband_denoise
# --------------------------------------------------------------------------- #
def bilateral_filter(
    image: PngImage,
    *,
    spatial_sigma: float,
    range_sigma: float,
) -> bytes:
    """Edge-preserving 2D bilateral filter over the 8-bit RGB raster.

    Weights are ``exp(-|p-q|^2 / 2 sigma_s^2) * exp(-|I(p)-I(q)|^2 / 2 sigma_r^2)``
    with ``sigma_r`` expressed in *normalized* code units (0..1), exactly as the
    operation contract declares, and the radius is ``ceil(2 * sigma_s)`` so the
    kernel is a stated function of the parameter rather than a constant.
    """
    radius = max(1, int(math.ceil(2.0 * spatial_sigma)))
    two_ss = 2.0 * spatial_sigma * spatial_sigma
    two_sr = 2.0 * (range_sigma**2)
    spatial: list[list[float]] = [
        [math.exp(-((dy * dy + dx * dx) / two_ss)) for dx in range(-radius, radius + 1)]
        for dy in range(-radius, radius + 1)
    ]
    width, height = image.width, image.height
    source = image.pixels
    out = bytearray(len(source))
    range_lut = [math.exp(-((delta / 255.0) ** 2) / two_sr) for delta in range(256)]
    for y in range(height):
        for x in range(width):
            base = (y * width + x) * 3
            centre = (source[base], source[base + 1], source[base + 2])
            total_w = 0.0
            sums = [0.0, 0.0, 0.0]
            for dy in range(-radius, radius + 1):
                ny = y + dy
                if ny < 0 or ny >= height:
                    continue
                row_weights = spatial[dy + radius]
                for dx in range(-radius, radius + 1):
                    nx = x + dx
                    if nx < 0 or nx >= width:
                        continue
                    neighbour_base = (ny * width + nx) * 3
                    neighbour = (
                        source[neighbour_base],
                        source[neighbour_base + 1],
                        source[neighbour_base + 2],
                    )
                    delta = (
                        (centre[0] - neighbour[0]) ** 2
                        + (centre[1] - neighbour[1]) ** 2
                        + (centre[2] - neighbour[2]) ** 2
                    )
                    # |I(p)-I(q)|^2 in normalized code units, read from a LUT for
                    # the dominant single-channel term and scaled for the sum.
                    weight = (
                        row_weights[dx + radius] * range_lut[min(255, int(math.sqrt(delta / 3.0)))]
                    )
                    total_w += weight
                    sums[0] += weight * neighbour[0]
                    sums[1] += weight * neighbour[1]
                    sums[2] += weight * neighbour[2]
            for channel in range(3):
                if not total_w:  # pragma: no cover - the centre pixel always weights 1
                    out[base + channel] = centre[channel]
                else:
                    out[base + channel] = int(sums[channel] / total_w + 0.5)
    return bytes(out)


def dither_offset(x: int, y: int) -> float:
    """Deterministic TPDF + 4x4 Bayer dither in [-0.5, 0.5) code units."""
    bayer = (_BAYER_4[y & 3][x & 3] + 0.5) / 16.0 - 0.5
    # Two independent uniform draws, summed -> triangular PDF (deterministic).
    uniform_a = ((x * 7919 + y * 104729 + 12345) % 1024) / 1024.0
    uniform_b = ((x * 6271 + y * 32533 + 7919) % 1024) / 1024.0
    tpdf = uniform_a + uniform_b - 1.0
    return 0.5 * bayer + 0.5 * tpdf


def _banding_gradient_variance(pixels: bytes, width: int, height: int) -> float:
    """Variance of horizontal code-value gradients (a banding proxy)."""
    gradients: list[float] = []
    for y in range(height):
        row = y * width * 3
        for x in range(width - 1):
            base = row + x * 3
            gradients.append(float(pixels[base] - pixels[base + 3]))
    if not gradients:
        return 0.0
    mean = sum(gradients) / len(gradients)
    return sum((value - mean) ** 2 for value in gradients) / len(gradients)


def _psnr(reference: bytes, candidate: bytes) -> float:
    """PSNR in dB between two equally sized 8-bit rasters."""
    squared = 0
    for left, right in zip(reference, candidate, strict=True):
        difference = int(left) - int(right)
        squared += difference * difference
    mse = squared / len(reference)
    if mse == 0:
        return 99.0
    return 10.0 * math.log10((255.0**2) / mse)


def execute_deband_denoise(
    input_path: str | Path,
    output_path: str | Path,
    *,
    spatial_sigma: float = 1.5,
    range_sigma: float = 0.06,
    dither_strength: float = 1.0,
) -> ColorOperationResult:
    """Deband and denoise a frame with a bilateral filter plus quiet dither."""
    sigma_s = _number("spatial_sigma", spatial_sigma, 0.1, 10.0, open_low=True)
    sigma_r = _number("range_sigma", range_sigma, 0.005, 0.5, open_low=True)
    strength = _number("dither_strength", dither_strength, 0.0, 2.0)
    image, input_bytes = _read_source(input_path)

    filtered = bilateral_filter(image, spatial_sigma=sigma_s, range_sigma=sigma_r)
    out = bytearray(len(filtered))
    for y in range(image.height):
        for x in range(image.width):
            base = (y * image.width + x) * 3
            offset = strength * dither_offset(x, y)
            for channel in range(3):
                value = filtered[base + channel] + offset
                out[base + channel] = min(255, max(0, int(value + 0.5)))
    debanded = PngImage(width=image.width, height=image.height, pixels=bytes(out))

    before = _banding_gradient_variance(image.pixels, image.width, image.height)
    after = _banding_gradient_variance(debanded.pixels, image.width, image.height)
    metrics = {
        "psnr_db": _psnr(image.pixels, debanded.pixels),
        "banding_gradient_variance_before": before,
        "banding_gradient_variance_after": after,
        "banding_gradient_variance_reduction": before - after,
        "dither_applied": strength,
        "pixels": float(image.width * image.height),
    }
    parameters = {
        "spatial_sigma": _exact_fraction("spatial_sigma", sigma_s),
        "range_sigma": _exact_fraction("range_sigma", sigma_r),
        "dither_strength": _exact_fraction("dither_strength", strength),
    }
    return _finish(
        OPERATION_DEBAND_DENOISE,
        Path(input_path),
        Path(output_path),
        input_bytes,
        debanded,
        parameters,
        metrics,
    )
