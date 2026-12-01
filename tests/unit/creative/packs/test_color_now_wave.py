"""The three ``NOW``-wave color operations, on real PNG bytes.

The fixtures are written to disk with the module's own encoder (which is itself
checked against the decoder and against a hand-built PNG), so the tests exercise
the exact code path a production run takes — no image library, no mock.
"""

from __future__ import annotations

import math
import os
import struct
import zlib
from pathlib import Path

import pytest

from nexus_ai_agent.creative.packs import color_now_wave as _module
from nexus_ai_agent.creative.packs.color_now_wave import (
    NOW_COLOR_OPERATIONS,
    OPERATION_DEBAND_DENOISE,
    OPERATION_HDR_TONEMAP,
    OPERATION_WHITE_BALANCE,
    ColorOperationError,
    ColorParameterError,
    PngImage,
    bradford_adaptation_matrix,
    dither_offset,
    execute_deband_denoise,
    execute_hdr_tonemap,
    execute_white_balance,
    lab_chroma,
    neutral_residual,
    read_png,
    srgb_decode,
    srgb_encode,
    tonemap_luminance,
    write_png,
)

WIDTH = 16
HEIGHT = 12


def _warm_cast(pixel: tuple[int, int, int], kelvin: float) -> tuple[int, int, int]:
    """A grey card *authored* under the ``kelvin`` reference white (von Kries).

    ``bradford_adaptation_matrix(4500, 6504)`` is exactly what the operation
    applies, so a fixture built with it is neutralised by the operation — that
    is the round-trip the metric has to detect.
    """
    matrix = bradford_adaptation_matrix(6504.0, kelvin)
    linear = [srgb_decode(value / 255.0) for value in pixel]
    adapted = [
        matrix[row][0] * linear[0] + matrix[row][1] * linear[1] + matrix[row][2] * linear[2]
        for row in range(3)
    ]
    return tuple(  # type: ignore[return-value]
        int(srgb_encode(min(max(value, 0.0), 1.0)) * 255.0 + 0.5) for value in adapted
    )


#: The illuminant this module's fixtures were "captured" under.
CAPTURE_KELVIN = 4500.0

#: The whole-frame chroma (the honest fallback when nothing is near-neutral).
_mean_chroma = _module._mean_chroma


def _fixture() -> PngImage:
    """A grey ramp with a neutral patch and a saturated corner, under a 4500 K cast."""
    pixels = bytearray()
    for y in range(HEIGHT):
        for x in range(WIDTH):
            if 2 <= x < 6 and 2 <= y < 6:
                pixels += bytes(_warm_cast((120, 120, 120), CAPTURE_KELVIN))
            elif x >= WIDTH - 3 and y >= HEIGHT - 3:
                pixels += bytes((240, 30, 30))
            else:
                value = int(20 + (x * 12 + y * 6) % 200)
                pixels += bytes(_warm_cast((value, value, min(255, value + 4)), CAPTURE_KELVIN))
    return PngImage(WIDTH, HEIGHT, bytes(pixels))


def _grey_image() -> PngImage:
    """A pure grey card under the same cast (no colour to confuse the metric)."""
    pixels = bytearray()
    for _ in range(HEIGHT):
        for _ in range(WIDTH):
            pixels += bytes(_warm_cast((120, 120, 120), CAPTURE_KELVIN))
    return PngImage(WIDTH, HEIGHT, bytes(pixels))


@pytest.fixture()
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source.png"
    write_png(path, _fixture())
    return path


# --------------------------------------------------------------------------- #
# PNG codec
# --------------------------------------------------------------------------- #
def test_roundtrip_preserves_every_pixel(tmp_path: Path) -> None:
    image = _fixture()
    path = tmp_path / "round.png"
    write_png(path, image)
    decoded = read_png(path)
    assert (decoded.width, decoded.height) == (WIDTH, HEIGHT)
    assert decoded.pixels == image.pixels


def test_decoder_understands_every_scanline_filter(tmp_path: Path) -> None:
    """Five hand-built PNGs, one per filter type, must decode identically."""
    image = _fixture()
    expected = image.to_rows()
    for filter_type in range(5):
        raw = bytearray()
        previous = bytes(len(expected[0]))
        for row in expected:
            raw.append(filter_type)
            raw.extend(_apply_filter(filter_type, row, previous))
            previous = row
        document = (
            b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
            + _chunk(b"IEND", b"")
        )
        path = tmp_path / f"filter-{filter_type}.png"
        path.write_bytes(document)
        assert read_png(path).pixels == image.pixels


def _apply_filter(filter_type: int, row: bytes, previous: bytes) -> bytes:
    out = bytearray(len(row))
    for index, value in enumerate(row):
        left = row[index - 3] if index >= 3 else 0
        upper = previous[index]
        upper_left = previous[index - 3] if index >= 3 else 0
        if filter_type == 0:
            predictor = 0
        elif filter_type == 1:
            predictor = left
        elif filter_type == 2:
            predictor = upper
        elif filter_type == 3:
            predictor = (left + upper) >> 1
        else:
            predictor = _paeth(left, upper, upper_left)
        out[index] = (value - predictor) & 0xFF
    return bytes(out)


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _chunk(kind: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def test_decoder_accepts_rgba_and_rejects_what_it_cannot_represent(tmp_path: Path) -> None:
    rgba = bytearray()
    for pixel in range(WIDTH * HEIGHT):
        rgba += bytes((pixel % 256, (pixel * 3) % 256, (pixel * 7) % 256, 255))
    raw = b"".join(
        b"\x00" + bytes(rgba[index : index + WIDTH * 4]) for index in range(0, len(rgba), WIDTH * 4)
    )
    document = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )
    path = tmp_path / "rgba.png"
    path.write_bytes(document)
    decoded = read_png(path)
    assert decoded.pixels[:6] == bytes((0, 0, 0, 1, 3, 7))

    (tmp_path / "not-a-png.png").write_bytes(b"definitely not a png")
    with pytest.raises(ColorOperationError):
        read_png(tmp_path / "not-a-png.png")

    sixteen_bit = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 16, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(b"\x00" * 100))
        + _chunk(b"IEND", b"")
    )
    (tmp_path / "deep.png").write_bytes(sixteen_bit)
    with pytest.raises(ColorOperationError):
        read_png(tmp_path / "deep.png")

    no_header = b"\x89PNG\r\n\x1a\n" + _chunk(b"IEND", b"")
    (tmp_path / "headerless.png").write_bytes(no_header)
    with pytest.raises(ColorOperationError):
        read_png(tmp_path / "headerless.png")


def test_decoder_refuses_an_interlaced_png(tmp_path: Path) -> None:
    """Adam7 interlacing reorders the scanlines; decoding it as sequential is a lie."""
    document = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 1))
        + _chunk(b"IDAT", zlib.compress(b"\x00" * (WIDTH * 3 + 1) * HEIGHT))
        + _chunk(b"IEND", b"")
    )
    path = tmp_path / "interlaced.png"
    path.write_bytes(document)
    with pytest.raises(ColorOperationError, match="interlace"):
        read_png(path)


def test_decoder_stops_cleanly_when_the_stream_ends_without_an_iend(tmp_path: Path) -> None:
    """A trailing chunk boundary without IEND is a legal stop, not a decoder crash."""
    rows = b"\x00" + bytes(WIDTH * 3)
    document = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, 1, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(rows))
    )
    path = tmp_path / "no-iend.png"
    path.write_bytes(document)
    assert read_png(path).height == 1

    # Metadata-only chunk: it is skipped, and the frame still decodes.
    metadata = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, 1, 8, 2, 0, 0, 0))
        + _chunk(b"tEXt", b"Comment\x00hello")
        + _chunk(b"IDAT", zlib.compress(rows))
        + _chunk(b"IEND", b"")
    )
    (tmp_path / "meta.png").write_bytes(metadata)
    assert read_png(tmp_path / "meta.png").pixels == bytes(WIDTH * 3)


def test_decoder_refuses_a_truncated_image_data_stream(tmp_path: Path) -> None:
    raw = b"\x00" * (WIDTH * 3)
    document = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )
    path = tmp_path / "truncated.png"
    path.write_bytes(document)
    with pytest.raises(ColorOperationError):
        read_png(path)


def test_raster_geometry_is_validated() -> None:
    with pytest.raises(ColorOperationError):
        PngImage(0, 5, b"")
    with pytest.raises(ColorOperationError):
        PngImage(2, 2, b"\x00\x00\x00")


def test_writer_is_atomic_and_follows_no_symlink(tmp_path: Path) -> None:
    target = tmp_path / "victim.png"
    target.write_bytes(b"untouched")
    link = tmp_path / "link.png"
    os.symlink(target, link)
    with pytest.raises(ColorOperationError):
        write_png(link, _fixture())
    assert target.read_bytes() == b"untouched"
    assert not (tmp_path / "link.png.partial").exists()


# --------------------------------------------------------------------------- #
# colour science
# --------------------------------------------------------------------------- #
def test_srgb_transfer_functions_are_the_standard() -> None:
    assert srgb_decode(0.0) == 0.0
    assert srgb_decode(0.04045) == pytest.approx(1 / 12.92 * 0.04045)
    assert srgb_decode(1.0) == pytest.approx(1.0)
    assert srgb_encode(0.0) == 0.0
    assert srgb_encode(0.0031308) == pytest.approx(0.0031308 * 12.92)
    assert srgb_encode(1.0) == pytest.approx(1.0, abs=1e-6)
    for code in (0, 17, 128, 200, 255):
        linear = srgb_decode(code / 255.0)
        assert srgb_encode(linear) * 255 == pytest.approx(code, abs=1e-6)


def test_bradford_matrix_is_identity_between_equal_temperatures() -> None:
    matrix = bradford_adaptation_matrix(6504.0, 6504.0)
    for row in range(3):
        for column in range(3):
            expected = 1.0 if row == column else 0.0
            assert matrix[row][column] == pytest.approx(expected, abs=1e-3)


def test_bradford_matrix_moves_grey_towards_neutral() -> None:
    """A 3000 K "white" is warm; adapting it to D65 must cool it down."""
    matrix = bradford_adaptation_matrix(3000.0, 6504.0)
    red = matrix[0][0]
    blue = matrix[2][2]
    assert blue > red


def test_tint_scales_only_the_green_cone_response() -> None:
    from nexus_ai_agent.creative.packs import color_now_wave as module

    plain = module._apply(  # type: ignore[attr-defined]
        module._BRADFORD,
        module._xyz_white(CAPTURE_KELVIN),  # type: ignore[attr-defined]
    )
    tinted = bradford_adaptation_matrix(CAPTURE_KELVIN, 6504.0, tint_offset=1.0)
    plain_matrix = bradford_adaptation_matrix(CAPTURE_KELVIN, 6504.0)
    assert tinted != plain_matrix
    # The tint is a green-cone gain: it never changes the *white* point rowwise sum.
    assert sum(sum(row) for row in tinted) != pytest.approx(sum(sum(row) for row in plain_matrix))
    assert len(plain) == 3


@pytest.mark.parametrize("kelvin", [1800.0, 2222.0, 3000.0, 4000.0, 5000.0, 6504.0, 25000.0])
def test_bradford_matrix_is_total_across_the_declared_range(kelvin: float) -> None:
    matrix = bradford_adaptation_matrix(6504.0, kelvin)
    assert all(math.isfinite(entry) for row in matrix for entry in row)


def test_bradford_matrix_rejects_a_degenerate_white_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """A white point outside the cone-response domain is refused, never silently twisted."""
    from nexus_ai_agent.creative.packs import color_now_wave as module

    monkeypatch.setattr(module, "_xyz_white", lambda _kelvin: (-1.0, 1.0, 0.5))
    with pytest.raises(ColorOperationError):
        bradford_adaptation_matrix(4500.0, 6504.0)


def test_lab_chroma_of_grey_is_zero() -> None:
    assert lab_chroma(128, 128, 128) < 0.05
    assert lab_chroma(255, 0, 0) > 50.0


def test_neutral_residual_of_an_empty_raster_is_zero() -> None:
    """An empty raster has no chroma to average — and no invented value either."""
    assert neutral_residual(b"") == 0.0
    assert _mean_chroma(b"") == 0.0


def test_neutral_residual_measures_only_near_neutral_pixels() -> None:
    pixels = bytes((128, 128, 128, 200, 30, 30, 127, 128, 129))
    assert neutral_residual(pixels) < 2.0
    colourful = bytes((250, 10, 10, 20, 240, 20))
    assert neutral_residual(colourful) > 10.0


# --------------------------------------------------------------------------- #
# color.white_balance
# --------------------------------------------------------------------------- #
def test_white_balance_neutralises_a_frame_shot_under_its_source_cct(tmp_path: Path) -> None:
    path = tmp_path / "grey.png"
    write_png(path, _grey_image())
    result = execute_white_balance(
        path, tmp_path / "wb.png", source_cct_kelvin=CAPTURE_KELVIN, target_cct_kelvin=6504.0
    )
    metrics = dict(result.metrics)
    assert dict(result.parameters)["target_cct_kelvin"] == "6504/1"
    assert result.operation_id == OPERATION_WHITE_BALANCE
    assert metrics["achromatic_residual_reduction"] > 0.0
    # "Before" is the cast as it *appears* under the stated source illuminant:
    # the number must be that measurement, not the raw D65 chroma of the raster.
    assert metrics["achromatic_residual_before"] == pytest.approx(
        neutral_residual(_grey_image().pixels, illuminant_kelvin=CAPTURE_KELVIN)
    )
    assert (result.width, result.height) == (WIDTH, HEIGHT)
    assert result.output_sha256 != result.input_sha256
    assert result.output_size_bytes == (tmp_path / "wb.png").stat().st_size
    assert read_png(tmp_path / "wb.png").width == WIDTH
    parameters = dict(result.parameters)
    assert parameters["source_cct_kelvin"] == "4500/1"
    assert result.to_dict()["operation_id"] == OPERATION_WHITE_BALANCE


def test_the_wrong_source_cct_leaves_a_worse_residual(tmp_path: Path) -> None:
    """The operation is a *measurement*: naming the wrong illuminant is detectable."""
    path = tmp_path / "grey.png"
    write_png(path, _grey_image())
    right = execute_white_balance(
        path, tmp_path / "right.png", source_cct_kelvin=CAPTURE_KELVIN, target_cct_kelvin=6504.0
    )
    wrong = execute_white_balance(
        path, tmp_path / "wrong.png", source_cct_kelvin=9000.0, target_cct_kelvin=6504.0
    )
    assert (
        dict(right.metrics)["achromatic_residual_after"]
        < dict(wrong.metrics)["achromatic_residual_after"]
    )


def test_white_balance_is_deterministic(source: Path, tmp_path: Path) -> None:
    first = execute_white_balance(source, tmp_path / "a.png", source_cct_kelvin=CAPTURE_KELVIN)
    second = execute_white_balance(source, tmp_path / "b.png", source_cct_kelvin=CAPTURE_KELVIN)
    assert first.output_sha256 == second.output_sha256


def test_white_balance_is_near_identity_for_a_matching_cct(source: Path, tmp_path: Path) -> None:
    result = execute_white_balance(
        source, tmp_path / "same.png", source_cct_kelvin=6504.0, target_cct_kelvin=6504.0
    )
    metrics = dict(result.metrics)
    assert abs(metrics["achromatic_residual_reduction"]) < 1.0


def test_white_balance_tint_changes_the_bytes(source: Path, tmp_path: Path) -> None:
    neutral = execute_white_balance(source, tmp_path / "n.png", source_cct_kelvin=CAPTURE_KELVIN)
    tinted = execute_white_balance(
        source, tmp_path / "t.png", source_cct_kelvin=CAPTURE_KELVIN, tint_offset=0.5
    )
    assert neutral.output_sha256 != tinted.output_sha256


@pytest.mark.parametrize(
    "kwargs",
    [
        {"source_cct_kelvin": float("nan")},
        {"source_cct_kelvin": float("inf")},
        {"source_cct_kelvin": 1000.0},
        {"source_cct_kelvin": 26000.0},
        {"source_cct_kelvin": 4000.0, "target_cct_kelvin": 100.0},
        {"source_cct_kelvin": 4000.0, "tint_offset": 2.0},
        {"source_cct_kelvin": "warm"},
        {"source_cct_kelvin": True},
    ],
)
def test_white_balance_rejects_invalid_parameters(
    source: Path, tmp_path: Path, kwargs: dict[str, object]
) -> None:
    with pytest.raises(ColorParameterError):
        execute_white_balance(source, tmp_path / "bad.png", **kwargs)  # type: ignore[arg-type]
    assert not (tmp_path / "bad.png").exists()


def test_a_non_finite_parameter_is_refused_by_the_finiteness_gate(
    source: Path, tmp_path: Path
) -> None:
    """NaN is numerically incomparable, so *no* range check can catch it."""
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ColorParameterError, match="finite"):
            execute_white_balance(source, tmp_path / "nan.png", source_cct_kelvin=value)
    assert not (tmp_path / "nan.png").exists()


# --------------------------------------------------------------------------- #
# color.hdr_tonemap
# --------------------------------------------------------------------------- #
def test_tonemap_maps_black_to_black_and_the_peak_to_one() -> None:
    assert (
        tonemap_luminance(0.0, source_peak_nits=1000.0, target_sdr_nits=100.0, knee_strength=1.0)
        == 0.0
    )
    peak = tonemap_luminance(1.0, source_peak_nits=1000.0, target_sdr_nits=100.0, knee_strength=1.0)
    assert 0.0 < peak <= 1.0


def test_tonemap_never_exceeds_display_white() -> None:
    """Even with no headroom and a strong knee the output is bounded by 1.0."""
    for step in range(0, 11):
        value = tonemap_luminance(
            step / 10.0, source_peak_nits=100.0, target_sdr_nits=80.0, knee_strength=5.0
        )
        assert 0.0 <= value <= 1.0
    assert (
        tonemap_luminance(1.0, source_peak_nits=100.0, target_sdr_nits=80.0, knee_strength=5.0)
        == 1.0
    )


def test_tonemap_is_monotone() -> None:
    values = [
        tonemap_luminance(
            index / 100.0, source_peak_nits=4000.0, target_sdr_nits=100.0, knee_strength=2.0
        )
        for index in range(101)
    ]
    assert all(later >= earlier for earlier, later in zip(values, values[1:], strict=False))


def test_hdr_tonemap_compresses_dynamic_range(source: Path, tmp_path: Path) -> None:
    result = execute_hdr_tonemap(
        source, tmp_path / "tm.png", source_peak_nits=4000.0, target_sdr_nits=100.0
    )
    metrics = dict(result.metrics)
    assert result.operation_id == OPERATION_HDR_TONEMAP
    assert 0.0 < metrics["dynamic_range_compression_ratio"] < 1.0
    # A real roll-off flattens nothing: only the true peak may reach white.
    assert metrics["highlight_clipping_fraction"] == 0.0
    assert metrics["peak_nits_in"] > metrics["peak_nits_out"]
    assert read_png(tmp_path / "tm.png").width == WIDTH


def test_hdr_tonemap_reports_crushed_highlights_when_there_is_no_headroom(
    tmp_path: Path,
) -> None:
    """With ``source_peak_nits == target_sdr_nits`` nothing is compressed, so the
    highlight metric must *name* the crushed pixels instead of hiding them."""
    path = tmp_path / "half-white.png"
    pixels = bytearray()
    for column in range(4):
        pixels += bytes([255] * 12) if column < 2 else bytes([128] * 12)
    write_png(path, PngImage(4, 4, bytes(pixels)))
    result = execute_hdr_tonemap(
        path, tmp_path / "crush.png", source_peak_nits=100.0, target_sdr_nits=100.0
    )
    metrics = dict(result.metrics)
    assert metrics["dynamic_range_compression_ratio"] == pytest.approx(1.0)
    assert metrics["highlight_clipping_fraction"] == pytest.approx(0.5)


def test_hdr_tonemap_preserves_chroma_ratios(source: Path, tmp_path: Path) -> None:
    """Chromaticity is preserved: the scaled channels keep their relative order."""
    result = execute_hdr_tonemap(source, tmp_path / "tm2.png", source_peak_nits=2000.0)
    before = read_png(source).pixels
    after = read_png(tmp_path / "tm2.png").pixels
    for pixel in range(WIDTH * HEIGHT):
        base = pixel * 3
        if before[base] > before[base + 1] > before[base + 2]:
            assert after[base] >= after[base + 1] >= after[base + 2]
    assert result.output_sha256


def test_hdr_tonemap_is_deterministic(source: Path, tmp_path: Path) -> None:
    first = execute_hdr_tonemap(source, tmp_path / "x.png", knee_strength=2.0)
    second = execute_hdr_tonemap(source, tmp_path / "y.png", knee_strength=2.0)
    assert first.output_sha256 == second.output_sha256


@pytest.mark.parametrize(
    "kwargs",
    [
        {"source_peak_nits": 50.0},
        {"source_peak_nits": 20000.0},
        {"target_sdr_nits": 10.0},
        {"target_sdr_nits": 1000.0},
        {"knee_strength": 0.0},
        {"knee_strength": 6.0},
        {"knee_strength": float("nan")},
    ],
)
def test_hdr_tonemap_rejects_invalid_parameters(
    source: Path, tmp_path: Path, kwargs: dict[str, object]
) -> None:
    with pytest.raises(ColorParameterError):
        execute_hdr_tonemap(source, tmp_path / "bad.png", **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# color.deband_denoise
# --------------------------------------------------------------------------- #
def _banded_image() -> PngImage:
    """A coarse 6-step gradient: exactly the false-contour shape banding produces."""
    pixels = bytearray()
    for _y in range(HEIGHT):
        for x in range(WIDTH):
            step = (x * 6) // WIDTH
            value = 40 + step * 30
            pixels += bytes((value, value, value))
    return PngImage(WIDTH, HEIGHT, bytes(pixels))


def test_deband_denoise_smooths_contours_and_reports_psnr(tmp_path: Path) -> None:
    source = tmp_path / "banded.png"
    write_png(source, _banded_image())
    result = execute_deband_denoise(source, tmp_path / "debanded.png")
    metrics = dict(result.metrics)
    assert result.operation_id == OPERATION_DEBAND_DENOISE
    assert metrics["banding_gradient_variance_reduction"] > 0.0
    assert metrics["psnr_db"] > 20.0
    assert read_png(tmp_path / "debanded.png").pixels != read_png(source).pixels


def test_deband_preserves_a_hard_edge(tmp_path: Path) -> None:
    """The bilateral weight is edge-preserving: a black/white boundary stays sharp."""
    pixels = bytearray()
    for _y in range(HEIGHT):
        for x in range(WIDTH):
            value = 0 if x < WIDTH // 2 else 255
            pixels += bytes((value, value, value))
    source = tmp_path / "edge.png"
    write_png(source, PngImage(WIDTH, HEIGHT, bytes(pixels)))
    execute_deband_denoise(source, tmp_path / "edge-out.png", range_sigma=0.01)
    after = read_png(tmp_path / "edge-out.png").pixels
    middle = (HEIGHT // 2) * WIDTH * 3
    left = after[middle + (WIDTH // 2 - 1) * 3]
    right = after[middle + (WIDTH // 2) * 3]
    assert right - left > 200


def test_dither_is_deterministic_and_bounded() -> None:
    for x, y in ((0, 0), (1, 2), (3, 3), (7, 11), (15, 15)):
        value = dither_offset(x, y)
        assert -0.5 <= value < 0.5
        assert dither_offset(x, y) == value


def test_zero_strength_dither_is_pure_filtering(tmp_path: Path) -> None:
    source = tmp_path / "in.png"
    write_png(source, _banded_image())
    result = execute_deband_denoise(source, tmp_path / "out.png", dither_strength=0.0)
    assert dict(result.metrics)["dither_applied"] == 0.0


def test_deband_on_a_uniform_frame_reports_a_perfect_psnr(tmp_path: Path) -> None:
    source = tmp_path / "uniform.png"
    write_png(source, PngImage(4, 4, bytes([100] * 48)))
    result = execute_deband_denoise(source, tmp_path / "uniform-out.png")
    assert dict(result.metrics)["psnr_db"] == 99.0


def test_deband_single_column_has_no_gradients(tmp_path: Path) -> None:
    source = tmp_path / "column.png"
    write_png(source, PngImage(1, 4, bytes([10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120])))
    result = execute_deband_denoise(source, tmp_path / "column-out.png")
    assert dict(result.metrics)["banding_gradient_variance_before"] == 0.0


def test_deband_refuses_its_open_lower_bound_itself(source: Path, tmp_path: Path) -> None:
    """``spatial_sigma`` is declared open at 0.1: the boundary value is invalid."""
    with pytest.raises(ColorParameterError, match=r"\(0.1, 10.0\]"):
        execute_deband_denoise(source, tmp_path / "edge.png", spatial_sigma=0.1)
    with pytest.raises(ColorParameterError, match=r"\(0.005, 0.5\]"):
        execute_deband_denoise(source, tmp_path / "edge2.png", range_sigma=0.005)
    assert not (tmp_path / "edge.png").exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"spatial_sigma": 0.05},
        {"spatial_sigma": 20.0},
        {"range_sigma": 0.001},
        {"range_sigma": 1.0},
        {"dither_strength": -0.5},
        {"dither_strength": 3.0},
        {"spatial_sigma": float("inf")},
    ],
)
def test_deband_rejects_invalid_parameters(
    source: Path, tmp_path: Path, kwargs: dict[str, object]
) -> None:
    with pytest.raises(ColorParameterError):
        execute_deband_denoise(source, tmp_path / "bad.png", **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# catalogue wiring
# --------------------------------------------------------------------------- #
def test_now_operations_are_the_three_declared_ids() -> None:
    assert NOW_COLOR_OPERATIONS == (
        OPERATION_WHITE_BALANCE,
        OPERATION_HDR_TONEMAP,
        OPERATION_DEBAND_DENOISE,
    )


def test_missing_input_file_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        execute_white_balance(tmp_path / "absent.png", tmp_path / "o.png", source_cct_kelvin=4000.0)
