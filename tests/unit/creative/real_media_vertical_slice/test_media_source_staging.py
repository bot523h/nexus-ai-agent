"""FS-1: the authorized input root and TOCTOU-safe staging, on real files.

Defect **FS-1** (remediation v3.13.0).  On unmodified main
``POST /execute {"source_path": "/etc/hostname"}`` read that file and echoed its
path back in a ``400`` body: there was no authorized root, no symlink refusal and
no defence against the file changing between ``lstat``, the hash and the decode.

Everything here runs on real files under ``tmp_path``: real symlinks, a real
FIFO, real byte streams and a real second thread.  Two seams are disclosed:

* ``[MOCK: kernel fault injection]`` wraps ``os.fstat`` so the *second* observation
  of one descriptor reports a different ``st_mtime_ns``.  This is the only way to
  make the "changed while read" race deterministic; no store, filesystem or
  hashing call is replaced.
* the concurrent-appender test is real: a thread appends while the copy runs.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from nexus_ai_agent.creative.real_media_vertical_slice import media_source_staging as staging
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import DEFAULT_LIMITS
from nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging import (
    MediaSourceRejectCode,
    MediaSourceRejected,
    discard_staged_source,
    stage_media_source,
)

MAX_BYTES = 4 * 1024 * 1024


@pytest.fixture
def root(tmp_path: Path) -> Path:
    directory = tmp_path / "media-root"
    directory.mkdir()
    return directory


@pytest.fixture
def stage_root(tmp_path: Path) -> Path:
    return tmp_path / "staging"


def _write(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _stage(root: Path, user_path: str, stage_root: Path, *, max_bytes: int = MAX_BYTES) -> object:
    return stage_media_source(str(root), user_path, max_bytes=max_bytes, stage_dir=str(stage_root))


def _code(root: Path, user_path: str, stage_root: Path, **kwargs: int) -> MediaSourceRejectCode:
    with pytest.raises(MediaSourceRejected) as caught:
        _stage(root, user_path, stage_root, **kwargs)
    return caught.value.code


# --------------------------------------------------------------------------- #
# Containment
# --------------------------------------------------------------------------- #


def test_relative_path_inside_the_root_is_staged(root: Path, stage_root: Path) -> None:
    payload = b"real media bytes" * 100
    _write(root / "clip.avi", payload)
    staged = _stage(root, "clip.avi", stage_root)
    assert isinstance(staged, staging.StagedSource)
    assert staged.sha256_hex == hashlib.sha256(payload).hexdigest()
    assert staged.size == len(payload)
    assert staged.relative_path == "clip.avi"
    assert Path(staged.staged_path).read_bytes() == payload
    discard_staged_source(staged)
    assert not Path(staged.staging_dir).exists()


def test_absolute_path_outside_the_root_is_rejected(root: Path, stage_root: Path) -> None:
    outside = _write(root.parent / "outside.bin", b"secret")
    assert _code(root, str(outside), stage_root) is MediaSourceRejectCode.REJECTED


def test_dotdot_escape_is_rejected(root: Path, stage_root: Path) -> None:
    _write(root.parent / "outside.bin", b"secret")
    assert _code(root, "../outside.bin", stage_root) is MediaSourceRejectCode.REJECTED
    assert _code(root, "../../etc/hostname", stage_root) is MediaSourceRejectCode.REJECTED


def test_symlink_inside_the_root_pointing_outside_is_rejected(root: Path, stage_root: Path) -> None:
    outside = _write(root.parent / "outside.bin", b"secret")
    (root / "link.bin").symlink_to(outside)
    assert _code(root, "link.bin", stage_root) is MediaSourceRejectCode.REJECTED


def test_symlink_as_a_middle_component_is_rejected(root: Path, stage_root: Path) -> None:
    real = root / "real-dir"
    _write(real / "clip.bin", b"bytes")
    (root / "alias").symlink_to(real)
    assert _code(root, "alias/clip.bin", stage_root) is MediaSourceRejectCode.REJECTED


def test_directory_is_rejected(root: Path, stage_root: Path) -> None:
    (root / "a-directory").mkdir()
    assert _code(root, "a-directory", stage_root) is MediaSourceRejectCode.REJECTED


def test_missing_file_is_rejected_with_the_same_code(root: Path, stage_root: Path) -> None:
    """No existence oracle: missing and symlink share one public code."""
    assert _code(root, "nope.bin", stage_root) is MediaSourceRejectCode.REJECTED


def test_empty_file_is_rejected(root: Path, stage_root: Path) -> None:
    _write(root / "empty.bin", b"")
    assert _code(root, "empty.bin", stage_root) is MediaSourceRejectCode.REJECTED


def test_oversize_file_is_rejected_as_too_large(root: Path, stage_root: Path) -> None:
    _write(root / "big.bin", b"x" * 1024)
    assert _code(root, "big.bin", stage_root, max_bytes=64) is MediaSourceRejectCode.TOO_LARGE


def test_fifo_is_rejected_without_blocking(root: Path, stage_root: Path) -> None:
    """A FIFO must never make the worker block: it is refused, not opened forever."""
    fifo = root / "pipe.bin"
    os.mkfifo(fifo)
    started = time.monotonic()
    assert _code(root, "pipe.bin", stage_root) is MediaSourceRejectCode.REJECTED
    assert time.monotonic() - started < 5.0


# --------------------------------------------------------------------------- #
# Root configuration
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("root_value", [None, "", "   "])
def test_unset_root_is_root_unset(root_value: str | None, root: Path, stage_root: Path) -> None:
    with pytest.raises(MediaSourceRejected) as caught:
        stage_media_source(root_value, "clip.bin", max_bytes=MAX_BYTES, stage_dir=str(stage_root))
    assert caught.value.code is MediaSourceRejectCode.ROOT_UNSET


def test_root_that_is_not_a_directory_is_root_unset(tmp_path: Path, stage_root: Path) -> None:
    not_a_dir = _write(tmp_path / "plain-file", b"x")
    with pytest.raises(MediaSourceRejected) as caught:
        stage_media_source(
            str(not_a_dir), "clip.bin", max_bytes=MAX_BYTES, stage_dir=str(stage_root)
        )
    assert caught.value.code is MediaSourceRejectCode.ROOT_UNSET


def test_root_is_used_through_realpath(root: Path, stage_root: Path) -> None:
    """A root reached through a symlink still confines to its real directory."""
    _write(root / "clip.bin", b"bytes")
    alias = root.parent / "root-alias"
    alias.symlink_to(root)
    staged = stage_media_source(
        str(alias), "clip.bin", max_bytes=MAX_BYTES, stage_dir=str(stage_root)
    )
    assert staged.relative_path == "clip.bin"
    discard_staged_source(staged)


# --------------------------------------------------------------------------- #
# TOCTOU
# --------------------------------------------------------------------------- #


def test_open_never_follows_a_symlink_that_appeared_after_the_walk(
    root: Path, stage_root: Path
) -> None:
    """``O_NOFOLLOW`` refuses a symlink even when the component walk is bypassed."""
    target = _write(root.parent / "outside.bin", b"secret")
    link = root / "swapped.bin"
    link.symlink_to(target)
    with pytest.raises(MediaSourceRejected) as caught:
        staging._open_verified(str(link), MAX_BYTES)
    assert caught.value.code is MediaSourceRejectCode.REJECTED


def test_file_replaced_by_a_symlink_between_two_calls_is_rejected(
    root: Path, stage_root: Path
) -> None:
    target = _write(root / "clip.bin", b"bytes")
    first = _stage(root, "clip.bin", stage_root)
    discard_staged_source(first)  # type: ignore[arg-type]
    target.unlink()
    target.symlink_to(root.parent / "outside.bin")
    assert _code(root, "clip.bin", stage_root) is MediaSourceRejectCode.REJECTED


def test_metadata_change_is_changed_during_read(
    root: Path, stage_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[MOCK: kernel fault injection] the second ``fstat`` reports a later mtime."""
    _write(root / "clip.bin", b"bytes" * 1000)
    real_fstat = os.fstat
    seen: list[int] = []

    def _drifting_fstat(descriptor: int) -> os.stat_result:
        info = real_fstat(descriptor)
        seen.append(descriptor)
        if len(seen) < 2:
            return info
        return os.stat_result(
            (
                info.st_mode,
                info.st_ino,
                info.st_dev,
                info.st_nlink,
                info.st_uid,
                info.st_gid,
                info.st_size,
                info.st_atime,
                info.st_mtime + 1,
                info.st_ctime,
            )
        )

    monkeypatch.setattr(staging.os, "fstat", _drifting_fstat)
    assert _code(root, "clip.bin", stage_root) is MediaSourceRejectCode.CHANGED_DURING_READ


def test_a_concurrent_writer_never_leaves_a_hash_that_disagrees_with_the_copy(
    root: Path, stage_root: Path
) -> None:
    """The recorded digest always describes the staged bytes, whichever branch wins.

    A real second thread appends while the copy streams.  The contract is not
    "must detect" (a fast copy may legitimately finish first) but "must never
    record a digest that the staged copy does not have".
    """
    source = root / "growing.bin"
    _write(source, b"0" * (3 * 1024 * 1024))
    stop = threading.Event()

    def _appender() -> None:
        while not stop.is_set():
            try:
                with open(source, "ab") as handle:
                    handle.write(b"append")
                    handle.flush()
            except OSError:  # pragma: no cover - the file may be retired
                return
            time.sleep(0.0005)

    worker = threading.Thread(target=_appender, daemon=True)
    worker.start()
    try:
        try:
            staged = stage_media_source(
                str(root), "growing.bin", max_bytes=MAX_BYTES, stage_dir=str(stage_root)
            )
        except MediaSourceRejected as exc:
            assert exc.code is MediaSourceRejectCode.CHANGED_DURING_READ
            return
        payload = Path(staged.staged_path).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == staged.sha256_hex
        assert len(payload) == staged.size
        discard_staged_source(staged)
    finally:
        stop.set()
        worker.join(timeout=5.0)


def test_a_failed_stage_leaves_no_directory_behind(root: Path, stage_root: Path) -> None:
    _write(root / "big.bin", b"y" * 4096)
    assert _code(root, "big.bin", stage_root, max_bytes=16) is MediaSourceRejectCode.TOO_LARGE
    leftovers = list(stage_root.glob("nx-media-stage-*")) if stage_root.exists() else []
    assert leftovers == []


def test_staging_file_is_owner_only(root: Path, stage_root: Path) -> None:
    _write(root / "clip.bin", b"bytes")
    staged = _stage(root, "clip.bin", stage_root)
    assert isinstance(staged, staging.StagedSource)
    assert os.stat(staged.staged_path).st_mode & 0o777 == 0o600
    discard_staged_source(staged)


@pytest.fixture(autouse=True)
def _limits_are_the_shipped_ones() -> Iterator[None]:
    """Pin the budget this module stages against to the shipped default."""
    assert DEFAULT_LIMITS.max_file_bytes > MAX_BYTES
    yield
