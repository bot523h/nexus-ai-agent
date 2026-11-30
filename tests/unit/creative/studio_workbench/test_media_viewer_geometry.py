"""Unit tests for viewer geometry and colorimetric scopes (Wave 2)."""

from __future__ import annotations

import numpy as np
import pytest

from nexus_ai_agent.creative.studio_workbench.media_viewer_geometry import (
    GamutStatus,
    ViewerViewportTransform,
    compute_luma_waveform,
    compute_rgb_parade,
    compute_vectorscope_cbcr,
    verify_cie1976_gamut_compliance,
)


def _frame(color: tuple[int, int, int], size: int = 4) -> np.ndarray:
    frame = np.zeros((size, size, 3), dtype=np.uint8)
    frame[:, :, 0], frame[:, :, 1], frame[:, :, 2] = color
    return frame


class TestViewerViewportTransform:
    def test_identity_round_trip(self) -> None:
        transform = ViewerViewportTransform.identity()
        assert transform.frame_to_canvas_coords(10.0, 20.0) == (10.0, 20.0)
        assert transform.canvas_to_frame_coords(10.0, 20.0) == (10.0, 20.0)
        assert transform.condition_number == pytest.approx(1.0)

    def test_pan_zoom_rotation_round_trip(self) -> None:
        transform = ViewerViewportTransform.from_pan_zoom_rotation(100.0, 50.0, 2.0, 30.0)
        canvas = transform.frame_to_canvas_coords(10.0, 20.0)
        frame = transform.canvas_to_frame_coords(*canvas)
        assert frame[0] == pytest.approx(10.0)
        assert frame[1] == pytest.approx(20.0)

    def test_letterbox(self) -> None:
        transform = ViewerViewportTransform.from_letterbox(1920.0, 1080.0, 640.0, 480.0)
        origin = transform.frame_to_canvas_coords(0.0, 0.0)
        assert origin[0] == pytest.approx(240.0)
        assert origin[1] == pytest.approx(0.0)

    def test_from_matrix(self) -> None:
        transform = ViewerViewportTransform.from_matrix(np.eye(3))
        assert transform.frame_to_canvas_coords(5.0, 6.0) == (5.0, 6.0)
        with pytest.raises(ValueError):
            ViewerViewportTransform.from_matrix(np.eye(2))
        with pytest.raises(ValueError):
            ViewerViewportTransform.from_matrix("x")  # type: ignore[arg-type]

    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            ViewerViewportTransform(((1.0, 0.0), (0.0, 1.0), (0.0, 0.0)))
        with pytest.raises(ValueError):
            ViewerViewportTransform(((float("inf"), 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
        with pytest.raises(ValueError):
            ViewerViewportTransform(((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.0)))
        with pytest.raises(ValueError):
            ViewerViewportTransform(((1e9, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
        with pytest.raises(ValueError):
            ViewerViewportTransform.from_pan_zoom_rotation(0.0, 0.0, 0.0, 0.0)
        with pytest.raises(ValueError):
            ViewerViewportTransform.from_pan_zoom_rotation(float("inf"), 0.0, 1.0, 0.0)
        with pytest.raises(ValueError):
            ViewerViewportTransform.from_pan_zoom_rotation(True, 0.0, 1.0, 0.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ViewerViewportTransform.from_letterbox(0.0, 1080.0, 640.0, 480.0)
        with pytest.raises(ValueError):
            ViewerViewportTransform.from_letterbox(True, 1080.0, 640.0, 480.0)  # type: ignore[arg-type]

    def test_mapping_validation(self) -> None:
        transform = ViewerViewportTransform.identity()
        with pytest.raises(ValueError):
            transform.frame_to_canvas_coords(float("inf"), 0.0)
        with pytest.raises(ValueError):
            transform.frame_to_canvas_coords(True, 0.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            transform.canvas_to_frame_coords(0.0, float("nan"))

    def test_clip_roi(self) -> None:
        transform = ViewerViewportTransform.identity()
        assert transform.clip_roi_to_canvas(-10.0, -10.0, 100.0, 100.0, 50.0, 50.0) == (
            0.0,
            0.0,
            50.0,
            50.0,
        )
        with pytest.raises(ValueError):
            transform.clip_roi_to_canvas(0.0, 0.0, 0.0, 10.0, 50.0, 50.0)
        with pytest.raises(ValueError):
            transform.clip_roi_to_canvas(100.0, 100.0, 200.0, 200.0, 50.0, 50.0)
        with pytest.raises(ValueError):
            transform.clip_roi_to_canvas(0.0, 0.0, 10.0, 10.0, 0.0, 50.0)
        with pytest.raises(ValueError):
            transform.clip_roi_to_canvas(float("inf"), 0.0, 10.0, 10.0, 50.0, 50.0)
        with pytest.raises(ValueError):
            transform.clip_roi_to_canvas(True, 0.0, 10.0, 10.0, 50.0, 50.0)  # type: ignore[arg-type]


class TestScopes:
    def test_luma_waveform_709(self) -> None:
        report = compute_luma_waveform(_frame((255, 0, 0)), "BT709", bins=256)
        assert report.mean_luma == pytest.approx(0.2126)
        assert report.total_pixels == 16
        assert sum(report.histogram) == 16

    def test_luma_waveform_2020(self) -> None:
        report = compute_luma_waveform(_frame((255, 0, 0)), "BT2020", bins=256)
        assert report.mean_luma == pytest.approx(0.2627)
        # Green carries 0.6780 of luminance in BT.2020 (BT.709 would say
        # 0.7152), so a green frame distinguishes the two standards.
        green = compute_luma_waveform(_frame((0, 255, 0)), "BT2020", bins=256)
        assert green.mean_luma == pytest.approx(0.6780)
        green_709 = compute_luma_waveform(_frame((0, 255, 0)), "BT709", bins=256)
        assert green_709.mean_luma == pytest.approx(0.7152)

    def test_luma_validation(self) -> None:
        with pytest.raises(ValueError):
            compute_luma_waveform(_frame((0, 0, 0)), "BT601")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            compute_luma_waveform(_frame((0, 0, 0)), bins=0)
        with pytest.raises(ValueError):
            compute_luma_waveform(_frame((0, 0, 0)), bins=True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            compute_luma_waveform("x")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            compute_luma_waveform(np.zeros((4, 4), dtype=np.uint8))
        with pytest.raises(ValueError):
            compute_luma_waveform(np.zeros((0, 0, 3), dtype=np.uint8))
        bad = np.zeros((2, 2, 3), dtype=np.float64)
        bad[0, 0, 0] = float("inf")
        with pytest.raises(ValueError):
            compute_luma_waveform(bad)

    def test_float_frame_clipped(self) -> None:
        frame = np.full((2, 2, 3), 2.0, dtype=np.float64)
        report = compute_luma_waveform(frame)
        assert report.mean_luma == pytest.approx(1.0)

    def test_rgb_parade(self) -> None:
        report = compute_rgb_parade(_frame((255, 0, 0)), bins=8)
        assert report.r_mean == pytest.approx(1.0)
        assert report.g_mean == pytest.approx(0.0)
        assert report.b_mean == pytest.approx(0.0)
        assert sum(report.r_histogram) == 16
        with pytest.raises(ValueError):
            compute_rgb_parade(_frame((0, 0, 0)), bins=-1)

    def test_vectorscope(self) -> None:
        report = compute_vectorscope_cbcr(_frame((255, 0, 0)), grid_size=8)
        assert report.grid_size == 8
        assert len(report.histogram) == 8
        assert 0.0 <= report.skin_tone_angle_deg <= 360.0
        assert report.has_excursion
        with pytest.raises(ValueError):
            compute_vectorscope_cbcr(_frame((0, 0, 0)), grid_size=0)
        with pytest.raises(ValueError):
            compute_vectorscope_cbcr(_frame((0, 0, 0)), grid_size=True)  # type: ignore[arg-type]

    def test_vectorscope_gray_no_excursion(self) -> None:
        report = compute_vectorscope_cbcr(_frame((128, 128, 128)), grid_size=8)
        assert not report.has_excursion
        assert report.saturation_excursion_fraction == pytest.approx(0.0)

    def test_gamut_pass(self) -> None:
        report = verify_cie1976_gamut_compliance(_frame((255, 0, 0)), "BT709")
        assert report.status is GamutStatus.PASS
        assert report.out_of_gamut_fraction == 0.0

    def test_gamut_out_of_gamut_hdr(self) -> None:
        frame = np.zeros((2, 2, 3), dtype=np.float64)
        frame[:, :, 0] = 1.0
        frame[:, :, 1] = -0.5
        report = verify_cie1976_gamut_compliance(frame, "BT709")
        assert report.status is GamutStatus.OUT_OF_GAMUT
        assert report.out_of_gamut_fraction == pytest.approx(1.0)

    def test_gamut_insufficient_evidence(self) -> None:
        empty = np.zeros((0, 0, 3), dtype=np.uint8)
        assert (
            verify_cie1976_gamut_compliance(empty, "BT709").status
            is GamutStatus.INSUFFICIENT_EVIDENCE
        )
        black = np.zeros((2, 2, 3), dtype=np.uint8)
        assert (
            verify_cie1976_gamut_compliance(black, "BT709").status
            is GamutStatus.INSUFFICIENT_EVIDENCE
        )

    def test_gamut_validation(self) -> None:
        with pytest.raises(ValueError):
            verify_cie1976_gamut_compliance(_frame((0, 0, 0)), "BT601")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            verify_cie1976_gamut_compliance("x", "BT709")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            verify_cie1976_gamut_compliance(np.zeros((4, 4), dtype=np.uint8), "BT709")
        bad = np.zeros((2, 2, 3), dtype=np.float64)
        bad[0, 0, 0] = float("inf")
        with pytest.raises(ValueError):
            verify_cie1976_gamut_compliance(bad, "BT709")

    def test_gamut_all_targets(self) -> None:
        gray = _frame((128, 128, 128))
        for target in ("BT709", "DCI_P3", "BT2020"):
            assert verify_cie1976_gamut_compliance(gray, target).status is GamutStatus.PASS
