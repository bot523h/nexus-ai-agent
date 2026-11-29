"""Shared fixtures for the NEF federation test package."""

from __future__ import annotations

from pathlib import Path

import pytest

from nexus_ai_agent.connect.key_provider import StaticKeyRing


@pytest.fixture()
def sandbox(tmp_path: Path) -> object:
    from nef_support import Sandbox

    return Sandbox.create(tmp_path)


@pytest.fixture()
def keyring() -> StaticKeyRing:
    return StaticKeyRing({"primary": bytes(range(32))}, active_key_id="primary")
