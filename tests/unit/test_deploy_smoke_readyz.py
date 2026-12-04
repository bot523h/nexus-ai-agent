"""Deploy-smoke tests for the sanitized fixed-body readiness contract."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from deploy_smoke import (  # noqa: E402
    CheckResult,
    check_contract,
    check_readyz,
    main,
    run_smoke,
)


class _ReadyzStub(BaseHTTPRequestHandler):
    """Small local HTTP server for the smoke check's own response contract."""

    mode = "healthy"

    def log_message(self, *_args: object) -> None:
        return None

    def _send(self, status: int, body: str | dict[str, str]) -> None:
        payload = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header(
            "Content-Type",
            "text/plain; charset=utf-8" if isinstance(body, str) else "application/json",
        )
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        self._send(403, {"detail": "forbidden"})

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send(200, {"status": "ok"})
            return
        if self.path != "/readyz":
            self._send(404, {})
            return
        if self.mode == "healthy":
            self._send(200, "ok")
        elif self.mode == "not_ready":
            self._send(503, "DATABASE_UNAVAILABLE")
        elif self.mode == "startup_not_ready":
            self._send(503, "STARTUP_NOT_COMPLETE")
        elif self.mode == "all_not_ready":
            self._send(503, "NOT_READY")
        else:
            self._send(503, "raw exception detail must not be accepted")


@pytest.fixture()
def server() -> Iterator[str]:
    stub_server = ThreadingHTTPServer(("127.0.0.1", 0), _ReadyzStub)
    thread = threading.Thread(target=stub_server.serve_forever, daemon=True)
    thread.start()
    _ReadyzStub.mode = "healthy"
    try:
        yield f"http://127.0.0.1:{stub_server.server_address[1]}"
    finally:
        stub_server.shutdown()
        thread.join(timeout=5)
        stub_server.server_close()


class TestReadyzCheckMatrix:
    def test_plain_ok_passes(self, server: str) -> None:
        result = check_readyz(server, timeout=2.0)
        assert result.status == "PASS"
        assert result.detail.endswith("200 ok")

    @pytest.mark.parametrize(
        ("mode", "reason"),
        [
            ("not_ready", "DATABASE_UNAVAILABLE"),
            ("startup_not_ready", "STARTUP_NOT_COMPLETE"),
            ("all_not_ready", "NOT_READY"),
        ],
    )
    def test_fixed_503_reasons_fail_actionably(self, server: str, mode: str, reason: str) -> None:
        _ReadyzStub.mode = mode
        result = check_readyz(server, timeout=2.0)
        assert result.status == "FAIL"
        assert reason in result.detail
        assert "roll back" in result.detail

    def test_unexpected_503_body_fails_without_echoing_as_a_valid_reason(self, server: str) -> None:
        _ReadyzStub.mode = "unsafe_detail"
        result = check_readyz(server, timeout=2.0)
        assert result.status == "FAIL"
        assert "raw exception detail" in result.detail
        assert "DATABASE_UNAVAILABLE" not in result.detail

    def test_unreachable_instance_fails_unreachable(self) -> None:
        result = check_readyz("http://127.0.0.1:9", timeout=1.0)
        assert result.status == "FAIL"
        assert "unreachable" in result.detail


class TestOfflineContractExtension:
    def test_contract_state_includes_readyz_route(self) -> None:
        results = check_contract(Path(__file__).resolve().parents[2])
        route_results = [result for result in results if "/readyz" in result.detail]
        assert route_results and all(result.status == "PASS" for result in route_results), results

    def test_run_smoke_offline_is_unaffected_without_url(self) -> None:
        results = run_smoke()
        assert all(isinstance(result, CheckResult) for result in results)
        assert {result.name for result in results} == {"manifest", "contract"}


class TestCliWiring:
    def test_cli_live_readyz_passes(self, server: str) -> None:
        assert main(["--url", server]) == 0

    def test_cli_rejects_removed_identity_flag(self) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(["--expect-version", "3.14.0"])
        assert excinfo.value.code == 2

    def test_cli_not_ready_exits_one(self, server: str) -> None:
        _ReadyzStub.mode = "not_ready"
        assert main(["--url", server]) == 1
