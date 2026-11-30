"""The device-side PWA client is shipped, reachable and pre-cached (web/README.md).

``#375`` added ``web/static/js/studio_resource_pack_pwa_client.js``; delivery is a
separate concern, so this module pins the three places that must agree before a
browser can ever load it: the Studio allow-list (``_ASSETS``), the HTML shell, and
the service-worker precache list.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_web as web
from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
    validate_pwa_client_js_contract,
)

ASSET_KEY = "js/studio_resource_pack_pwa_client.js"
PUBLIC_URL = "/studio/js/studio_resource_pack_pwa_client.js"


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "dashboard-secret-0123456789")
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    from nexus_ai_agent.api import app as app_module

    yield TestClient(app_module.app, base_url="https://testserver")
    settings_module.get_settings.cache_clear()


def test_pwa_client_is_registered_in_the_studio_allow_list() -> None:
    asset = web._ASSETS[ASSET_KEY]
    assert asset.media_type == "application/javascript; charset=utf-8"
    assert asset.source == web.STATIC_DIR / "js" / "studio_resource_pack_pwa_client.js"
    assert asset.source.is_file()
    assert f"/studio/{ASSET_KEY}" in web.PUBLIC_SHELL_PATHS


def test_pwa_client_is_served_as_valid_es2022_bytes(client: TestClient, tmp_path: Path) -> None:
    response = client.get(PUBLIC_URL)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/javascript; charset=utf-8"
    assert response.headers["content-security-policy"] == web.CONTENT_SECURITY_POLICY
    assert response.headers["x-content-type-options"] == "nosniff"

    served = tmp_path / "served_client.js"
    served.write_bytes(response.content)
    report = validate_pwa_client_js_contract(served)
    assert report.valid, report.problems
    assert report.byte_size == len(response.content)
    assert report.exported_symbols == (
        "PubgResourceGateController",
        "OpfsPackInstaller",
        "PrometheusPlaygroundClient",
    )


def test_html_shell_loads_the_pwa_client_module() -> None:
    html = (web.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    tags = re.findall(r'<script[^>]*\bsrc="([^"]+)"', html)
    assert tags == ["/studio/app.js", PUBLIC_URL]
    assert '<script type="module" src="/studio/app.js"></script>' in html


def test_service_worker_precaches_the_pwa_client() -> None:
    source = (web.STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    shell = source.split("const SHELL = [")[1].split("];")[0]
    listed = re.findall(r'"(/[^"]*)"', shell)
    assert PUBLIC_URL in listed
    # every precached shell path must resolve to an allow-listed asset
    keys = {
        "index.html" if path == "/studio/" else path.removeprefix("/studio/") for path in listed
    }
    assert keys <= set(web._ASSETS)
