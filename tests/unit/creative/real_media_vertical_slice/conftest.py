"""Shared fixtures: real bytes on disk, never mocks.

Every fixture here writes an actual container to ``tmp_path`` and the tests
decode it back from the filesystem.  The ``autouse`` settings cache reset keeps
``get_settings()`` from leaking an environment between tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from real_media_fixtures import (
    FRAME_RATE,
    SAMPLE_RATE,
    synthetic_audio,
    synthetic_frames,
)

from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    encode_media_container,
)


@pytest.fixture(autouse=True)
def clear_settings_cache() -> Iterator[None]:
    """A deployment env from one test must not leak into the next."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def frames_stack() -> np.ndarray:
    return synthetic_frames()


@pytest.fixture
def audio_pcm() -> np.ndarray:
    return synthetic_audio()


@pytest.fixture
def input_media(tmp_path: Path, frames_stack: np.ndarray, audio_pcm: np.ndarray) -> Path:
    """A real lossless AVI with video and PCM audio, written to disk."""
    path = tmp_path / "input.avi"
    encode_media_container(
        path,
        frames_stack,
        frame_rate=FRAME_RATE,
        audio_pcm=audio_pcm,
        audio_sample_rate=SAMPLE_RATE,
    )
    return path
