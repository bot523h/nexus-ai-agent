"""Unit tests for ``creative.catalog_runtime_closure._real_bytes``.

The dependency-free PNG codec is checked against Pillow as an independent
encoder (RGB/RGBA/gray/gray+alpha) and against hand-built scanlines for every
one of the five RFC 2083 filters and every refusal path. The pixel statistics
(luminance, Pearson, identity proxies, high-frequency energy, Beer-Lambert
skin absorbance) and the mask morphology are verified against closed-form
values.
"""

from __future__ import annotations

import hashlib
import io
import struct
import zlib

import numpy as np
import pytest
from PIL import Image

from nexus_ai_agent.creative.catalog_runtime_closure import _real_bytes as rb


def _png(
    width: int, height: int, ctype: int, depth: int, raw: bytes, *, ihdr_over: bytes | None = None
) -> bytes:
    ihdr = ihdr_over or struct.pack(">IIBBBBB", width, height, depth, ctype, 0, 0, 0)
    return (
        rb.PNG_SIGNATURE
        + rb._chunk(b"IHDR", ihdr)
        + rb._chunk(b"IDAT", zlib.compress(raw))
        + rb._chunk(b"IEND", b"")
    )


def _filtered(img: np.ndarray, channels: int, ftype: int) -> bytes:
    """Encode ``img`` (H, W, channels) into raw scanlines using filter ``ftype``."""
    h, w = img.shape[:2]
    flat = img.reshape(h, w * channels).astype(np.int32)
    prev = np.zeros(w * channels, dtype=np.int32)
    rows: list[bytes] = []
    for y in range(h):
        line = flat[y]
        if ftype == 0:
            enc = line
        elif ftype == 1:
            left = np.concatenate([np.zeros(channels, dtype=np.int32), line[:-channels]])
            enc = (line - left) & 0xFF
        elif ftype == 2:
            enc = (line - prev) & 0xFF
        elif ftype == 3:
            left = np.concatenate([np.zeros(channels, dtype=np.int32), line[:-channels]])
            enc = (line - ((left + prev) >> 1)) & 0xFF
        else:
            left = np.concatenate([np.zeros(channels, dtype=np.int32), line[:-channels]])
            upleft = np.concatenate([np.zeros(channels, dtype=np.int32), prev[:-channels]])
            enc = (
                np.array(
                    [
                        int(v) - rb._paeth(int(a), int(b), int(c))
                        for v, a, b, c in zip(line, left, prev, upleft, strict=True)
                    ]
                )
                & 0xFF
            )
        rows.append(bytes([ftype]) + enc.astype(np.uint8).tobytes())
        prev = line
    return b"".join(rows)


@pytest.fixture()
def rgb() -> np.ndarray:
    rng = np.random.default_rng(7)
    return rng.integers(0, 256, size=(9, 13, 3), dtype=np.uint8)


# --------------------------------------------------------------------------- #
# Arrays + statistics
# --------------------------------------------------------------------------- #


def test_freeze_array_copies_and_locks() -> None:
    src = np.arange(12, dtype=np.float64).reshape(3, 4)
    frozen = rb.freeze_array(src[:, ::-1])  # non-contiguous view in
    assert frozen.flags.c_contiguous and frozen.flags.writeable is False
    assert frozen.dtype == np.float32 and np.array_equal(frozen, src[:, ::-1])
    src[0, 0] = 99.0
    assert frozen[0, 0] == 3.0, "the frozen copy is independent of its source"
    with pytest.raises(ValueError):
        frozen[0, 0] = 1.0


def test_to_float01_and_to_uint8_are_inverse_and_fail_closed() -> None:
    u8 = np.array([[[0, 128, 255]]], dtype=np.uint8)
    f = rb.to_float01(u8)
    assert f.dtype == np.float32 and f[0, 0].tolist() == pytest.approx([0.0, 128 / 255, 1.0])
    assert np.array_equal(rb.to_uint8(f), u8)
    with pytest.raises(rb.PngError, match="expects a uint8"):
        rb.to_float01(f)
    with pytest.raises(rb.PngError, match=r"expected an \(H, W, >=3\) image"):
        rb.to_uint8(np.zeros((4, 4, 2), dtype=np.float32))
    with pytest.raises(rb.PngError, match=r"expected an \(H, W, >=3\) image"):
        rb.to_uint8(np.zeros((4, 4), dtype=np.float32))
    with pytest.raises(rb.PngError, match="NaN/Inf"):
        rb.to_uint8(np.full((2, 2, 3), np.nan, dtype=np.float32))
    # Clipping + rounding + extra channels dropped.
    clipped = rb.to_uint8(np.array([[[-0.5, 0.5, 2.0, 9.0]]], dtype=np.float32))
    assert clipped.tolist() == [[[0, 128, 255]]]
    assert clipped.dtype == np.uint8
    assert issubclass(rb.PngError, ValueError)


def test_luminance_follows_rec709() -> None:
    img = np.array(
        [[[1.0, 1.0, 1.0], [0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]],
        dtype=np.float32,
    )
    lum = rb.luminance(img)
    assert lum.dtype == np.float32 and lum.shape == (1, 5)
    assert lum[0].tolist() == pytest.approx([1.0, 0.0, 0.2126, 0.7152, 0.0722], rel=1e-5)
    assert rb.relative_luminance_mean(img) == pytest.approx(0.4, rel=1e-5)
    mask = np.array([[1.0, 0.0, 1.0, 0.0, 0.0]])
    assert rb.relative_luminance_mean(img, mask) == pytest.approx((1.0 + 0.2126) / 2, rel=1e-5)
    # An empty mask falls back to the whole frame.
    assert rb.relative_luminance_mean(img, np.zeros((1, 5))) == pytest.approx(0.4, rel=1e-5)


def test_pearson_and_identity_proxies() -> None:
    a = np.arange(10, dtype=np.float32)
    assert rb.pearson(a, a) == pytest.approx(1.0)
    assert rb.pearson(a, -a) == pytest.approx(-1.0)
    assert rb.pearson(a, 2.0 * a + 3.0) == pytest.approx(1.0)
    assert rb.pearson(np.ones(5), np.ones(5)) == 1.0  # degenerate: no variance
    assert rb.pearson(np.ones(1), np.zeros(1)) == 1.0  # degenerate: single sample
    img = np.random.default_rng(1).random((32, 32, 3), dtype=np.float32)
    assert rb.identity_correlation(img, img) == pytest.approx(1.0)
    assert rb.identity_correlation(img, 1.0 - img) == pytest.approx(-1.0)
    # A smooth illumination change keeps identity under the retinex proxy ...
    ys, xs = np.mgrid[0:32, 0:32].astype(np.float32)
    gain = 0.6 + 0.4 * (xs / 31.0)
    relit = np.clip(img * gain[..., None], 0.0, 1.0)
    assert rb.illumination_invariant_identity(img, relit) > rb.identity_correlation(img, relit)
    assert rb.illumination_invariant_identity(img, img) == pytest.approx(1.0)
    # ... and the block mean is an 8x8 grid of means.
    blocks = rb._block_mean(np.arange(64, dtype=np.float32).reshape(8, 8), 2)
    assert blocks.shape == (2, 2) and blocks[0, 0] == pytest.approx(13.5)  # rows/cols 0..3
    assert blocks[1, 1] == pytest.approx(49.5)  # rows/cols 4..7
    assert blocks[0, 1] == pytest.approx(17.5) and blocks[1, 0] == pytest.approx(45.5)


def test_high_frequency_energy_and_skin_absorbance() -> None:
    flat = np.full((16, 16, 3), 0.5, dtype=np.float32)
    assert rb.high_frequency_energy(flat) == pytest.approx(0.0, abs=1e-9)
    rng = np.random.default_rng(3)
    noisy = rng.random((16, 16, 3), dtype=np.float32)
    assert rb.high_frequency_energy(noisy) > 0.0
    empty = np.zeros((16, 16), dtype=np.float32)
    assert rb.high_frequency_energy(noisy, empty) == 0.0
    half = np.zeros((16, 16), dtype=np.float32)
    half[:8] = 1.0
    assert rb.high_frequency_energy(noisy, half) > 0.0
    skin = np.full((8, 8, 3), [0.5, 0.25, 0.125], dtype=np.float32)
    absorb = rb.skin_absorbance(skin, np.ones((8, 8)))
    assert absorb == pytest.approx(tuple(-np.log([0.5, 0.25, 0.125])), rel=1e-5)
    # Zero channels are clamped before the logarithm (no -inf).
    assert all(
        np.isfinite(v)
        for v in rb.skin_absorbance(np.zeros((4, 4, 3), dtype=np.float32), np.ones((4, 4)))
    )
    with pytest.raises(rb.PngError, match="skin mask is empty"):
        rb.skin_absorbance(skin, np.zeros((8, 8)))


def test_mask_morphology() -> None:
    ellipse = rb.ellipse_mask((21, 21), (10.0, 10.0), (5.0, 10.0))
    assert ellipse.shape == (21, 21) and ellipse.dtype == np.float32
    assert ellipse[10, 10] == 1.0 and ellipse[10, 0] == 1.0 and ellipse[10, 19] == 1.0
    assert ellipse[0, 10] == 0.0 and ellipse[4, 10] == 0.0 and ellipse.sum() > 0
    assert ellipse[5, 10] == 1.0 and ellipse[15, 10] == 1.0  # on the vertical boundary
    assert rb.ellipse_mask((5, 5), (2.0, 2.0), (0.0, 0.0))[2, 2] == 1.0  # degenerate radii
    rect = rb.rect_mask((6, 6), (1, 2), (2, 3))  # origin (x, y), size (w, h)
    assert rect.sum() == 6 and rect[2, 1] == 1.0 and rect[4, 2] == 1.0
    assert rect[1, 1] == 0.0 and rect[5, 1] == 0.0 and rect[2, 3] == 0.0
    assert rb.rect_mask((4, 4), (-5, -5), (2, 2)).sum() == 0.0  # clamped off-frame
    dot = np.zeros((7, 7), dtype=np.float32)
    dot[3, 3] = 1.0
    grown = rb.dilate_mask(dot, 2)  # 4-connected growth: a diamond of radius 2
    assert grown.sum() == 13 and grown[1, 3] == 1.0 and grown[3, 5] == 1.0
    assert grown[1, 1] == 0.0 and grown[0, 3] == 0.0
    assert rb.dilate_mask(dot, 1).sum() == 5.0
    assert rb.dilate_mask(dot, 0).sum() == 1.0
    # Saturating dilation stops early once the frame is full.
    assert rb.dilate_mask(dot, 50).sum() == 49.0
    assert rb.erode_mask(grown, 2).sum() == 1.0
    assert rb.erode_mask(dot, 1).sum() == 0.0
    with pytest.raises(ValueError, match="non-negative"):
        rb.dilate_mask(dot, -1)
    region = rb.Region(name="skin", mask=dot)
    assert region.name == "skin" and region.mask is dot
    with pytest.raises(AttributeError):
        region.name = "x"  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# PNG codec
# --------------------------------------------------------------------------- #


def test_encode_png_is_deterministic_and_valid(rgb: np.ndarray) -> None:
    png = rb.encode_png(rgb)
    assert png == rb.encode_png(rgb) and png.startswith(rb.PNG_SIGNATURE)
    assert rb.uint8_png_sha256(rgb) == (png, hashlib.sha256(png).hexdigest())
    # Pillow agrees it is a valid PNG with the same pixels.
    with Image.open(io.BytesIO(png)) as im:
        assert im.format == "PNG" and im.mode == "RGB" and im.size == (13, 9)
        assert np.array_equal(np.asarray(im), rgb)
    assert np.array_equal(rb.decode_png(png), rgb)
    with pytest.raises(rb.PngError, match="encode_png expects uint8"):
        rb.encode_png(rgb.astype(np.float32))
    with pytest.raises(rb.PngError, match="encode_png expects uint8"):
        rb.encode_png(rgb[..., :1])
    chunk = rb._chunk(b"IDAT", b"abc")
    assert chunk[:4] == b"\x00\x00\x00\x03" and chunk[4:8] == b"IDAT"
    assert struct.unpack(">I", chunk[-4:])[0] == zlib.crc32(b"IDATabc") & 0xFFFFFFFF


@pytest.mark.parametrize("ftype", [0, 1, 2, 3, 4])
def test_decode_png_reconstructs_every_scanline_filter(rgb: np.ndarray, ftype: int) -> None:
    png = _png(13, 9, 2, 8, _filtered(rgb, 3, ftype))
    assert np.array_equal(rb.decode_png(png), rgb)


def test_paeth_predictor_selects_the_right_neighbour() -> None:
    assert rb._paeth(10, 10, 10) == 10  # all equal -> a
    assert rb._paeth(20, 5, 5) == 20  # pa = 0 -> a
    assert rb._paeth(20, 20, 5) == 20  # pa = pb < pc -> a
    assert rb._paeth(0, 0, 10) == 0  # pa = pb < pc -> a
    assert rb._paeth(10, 0, 20) == 0  # pb < pa, pb <= pc -> b
    assert rb._paeth(5, 20, 5) == 20  # pb = 0 -> b
    assert rb._paeth(10, 0, 5) == 5  # pc < pa = pb -> c


@pytest.mark.parametrize(
    ("mode", "channels"),
    [("RGB", 3), ("RGBA", 4), ("L", 1), ("LA", 2)],
)
def test_decode_png_matches_pillow_for_every_supported_colour_type(
    mode: str, channels: int
) -> None:
    rng = np.random.default_rng(11)
    shape = (7, 11, channels) if channels > 1 else (7, 11)
    arr = rng.integers(0, 256, size=shape, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode=mode).save(buf, format="PNG")
    decoded = rb.decode_png(buf.getvalue())
    assert decoded.shape == (7, 11, 3) and decoded.dtype == np.uint8
    if channels == 3:
        assert np.array_equal(decoded, arr)
    elif channels == 4:
        assert np.array_equal(decoded, arr[..., :3])
    else:  # gray (alpha ignored): the gray level is replicated on RGB
        assert np.array_equal(decoded[..., 0], arr if channels == 1 else arr[..., 0])
        assert np.array_equal(decoded[..., 0], decoded[..., 2])


def test_decode_png_fails_closed_on_every_structural_defect(rgb: np.ndarray) -> None:
    good = _png(13, 9, 2, 8, _filtered(rgb, 3, 0))
    assert good.startswith(rb.PNG_SIGNATURE) and rb.PNG_SIGNATURE == b"\x89PNG\r\n\x1a\n"
    with pytest.raises(rb.PngError, match="not a PNG byte stream"):
        rb.decode_png(b"not a png at all")
    with pytest.raises(rb.PngError, match="not a PNG byte stream"):
        rb.decode_png(bytearray(b"\x00" * 32))
    with pytest.raises(rb.PngError, match="not a PNG byte stream"):
        rb.decode_png(42)  # type: ignore[arg-type]
    # Truncated chunk: declared length longer than the body.
    with pytest.raises(rb.PngError, match="chunk is truncated"):
        rb.decode_png(good[:-4])  # IEND length + tag survive, its CRC does not
    # CRC mismatch on the IDAT chunk.
    idat_at = good.index(b"IDAT")
    corrupted = bytearray(good)
    corrupted[idat_at + 9] ^= 0xFF
    with pytest.raises(rb.PngError, match="CRC mismatch"):
        rb.decode_png(bytes(corrupted))
    # Missing IHDR or IDAT.
    header_only = (
        rb.PNG_SIGNATURE
        + rb._chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
        + rb._chunk(b"IEND", b"")
    )
    with pytest.raises(rb.PngError, match="missing IHDR or IDAT"):
        rb.decode_png(header_only)
    with pytest.raises(rb.PngError, match="missing IHDR or IDAT"):
        rb.decode_png(rb.PNG_SIGNATURE + rb._chunk(b"IDAT", zlib.compress(b"\x00" * 7)))
    # Unsupported header fields.
    for over, _pattern in (
        (struct.pack(">IIBBBBB", 2, 2, 16, 2, 0, 0, 0), "only 8-bit"),
        (struct.pack(">IIBBBBB", 2, 2, 8, 2, 1, 0, 0), "only 8-bit"),
        (struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 1, 0), "only 8-bit"),
        (struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 1), "only 8-bit"),
    ):
        with pytest.raises(rb.PngError, match="only 8-bit"):
            rb.decode_png(_png(2, 2, 2, 8, b"\x00" * (3 * 7), ihdr_over=over))
    with pytest.raises(rb.PngError, match="unsupported PNG colour type 3"):
        rb.decode_png(_png(2, 2, 3, 8, b"\x00" * 6))
    # Wrong scanline length and unknown filter type.
    with pytest.raises(rb.PngError, match="wrong length"):
        rb.decode_png(_png(2, 2, 2, 8, b"\x00" * 10))
    with pytest.raises(rb.PngError, match="unknown PNG scanline filter 5"):
        rb.decode_png(_png(2, 2, 2, 8, b"\x05" + b"\x00" * 6 + b"\x00" + b"\x00" * 6))
    # Byte-array input is accepted.
    assert np.array_equal(rb.decode_png(bytearray(good)), rgb)


def test_decode_png_accepts_pngs_without_an_iend_chunk(rgb: np.ndarray) -> None:
    png = _png(13, 9, 2, 8, _filtered(rgb, 3, 0))
    stream = png[: png.index(b"IEND") - 4]  # drop IEND (length + tag + crc)
    assert np.array_equal(rb.decode_png(stream), rgb)


def test_decode_png_skips_ancillary_chunks(rgb: np.ndarray) -> None:
    stream = (
        rb.PNG_SIGNATURE
        + rb._chunk(b"IHDR", struct.pack(">IIBBBBB", 13, 9, 8, 2, 0, 0, 0))
        + rb._chunk(b"tEXt", b"Comment\x00hello")
        + rb._chunk(b"gAMA", struct.pack(">I", 45455))
        + rb._chunk(b"IDAT", zlib.compress(_filtered(rgb, 3, 2)))
        + rb._chunk(b"IEND", b"")
    )
    assert np.array_equal(rb.decode_png(stream), rgb)
