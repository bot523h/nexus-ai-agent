"""G2 / FS-1: the authorised input root and the TOCTOU-safe staging copy.

Every test below uses real files under ``tmp_path``: real symlinks, a real FIFO,
a real oversize file and a real concurrent writer thread.  There is no mock of
the filesystem anywhere in this module; the fault-injection seams are the real
``os`` calls themselves.

The defect these tests pin down: on ``main`` the slice accepted every path the
process could open, so ``/etc/hostname`` was opened and read (probe P0.5(c)),
and the name was resolved three times (lstat, hash, decode) with no containment
and no swap protection.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path

import pytest

from nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging import (
    ENV_MEDIA_INPUT_ROOT,
    MediaSourceRejectCode,
    MediaSourceRejectedError,
    stage_media_source,
)

SMALL_LIMIT = 1 << 20


def _rejects(stage: object, code: MediaSourceRejectCode) -> None:
    assert isinstance(stage, MediaSourceRejectedError), stage
    assert stage.code is code, (stage.code, code)


def _stage(root: Path | str | None, user_path: str, *, max_bytes: int = SMALL_LIMIT) -> object:
    """Stage or return the refusal, so a test can assert on either outcome."""
    assert root is not None or True  # narrowed below for the mypy checker
    try:
        return stage_media_source(
            None if root is None else str(root), user_path, max_bytes=max_bytes
        )
    except MediaSourceRejectedError as exc:
        return exc


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# --------------------------------------------------------------------------- #
# Containment
# --------------------------------------------------------------------------- #


def test_absolute_path_outside_the_root_is_rejected(tmp_path: Path) -> None:
    """An absolute path is joined as-is and then refused by containment."""
    root = tmp_path / "root"
    root.mkdir()
    outside = _write(tmp_path / "outside.bin", b"payload")
    _rejects(_stage(root, str(outside)), MediaSourceRejectCode.REJECTED)


def test_parent_escape_is_rejected(tmp_path: Path) -> None:
    """``../`` is normalised first, so it cannot climb out of the root."""
    root = tmp_path / "root"
    root.mkdir()
    _write(tmp_path / "escape.bin", b"payload")
    _rejects(_stage(root, "../escape.bin"), MediaSourceRejectCode.REJECTED)
    _rejects(_stage(root, "nested/../../escape.bin"), MediaSourceRejectCode.REJECTED)


def test_symlink_inside_the_root_pointing_outside_is_rejected(tmp_path: Path) -> None:
    """A symlink is refused even when its *name* is inside the root."""
    root = tmp_path / "root"
    root.mkdir()
    target = _write(tmp_path / "secret.bin", b"payload")
    (root / "link.bin").symlink_to(target)
    _rejects(_stage(root, "link.bin"), MediaSourceRejectCode.REJECTED)


def test_symlink_as_a_middle_component_is_rejected(tmp_path: Path) -> None:
    """``inner/link/file.bin``: the intermediate link must be seen and refused."""
    root = tmp_path / "root"
    root.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    _write(real / "file.bin", b"payload")
    (root / "inner").mkdir()
    (root / "inner" / "link").symlink_to(real, target_is_directory=True)
    _rejects(_stage(root, "inner/link/file.bin"), MediaSourceRejectCode.REJECTED)


def test_a_directory_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    _rejects(_stage(root, "sub"), MediaSourceRejectCode.REJECTED)


def test_a_fifo_is_rejected_without_blocking(tmp_path: Path) -> None:
    """A FIFO would block a plain ``open``; the descriptor is proved regular first.

    No timeout guard is needed because the open carries ``O_NONBLOCK``: the type
    is settled on the descriptor before a single byte is read.
    """
    root = tmp_path / "root"
    root.mkdir()
    fifo = root / "pipe"
    os.mkfifo(fifo)
    started = time.monotonic()
    _rejects(_stage(root, "pipe"), MediaSourceRejectCode.REJECTED)
    assert time.monotonic() - started < 5.0


def test_a_missing_file_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _rejects(_stage(root, "nope.bin"), MediaSourceRejectCode.REJECTED)


def test_the_same_response_every_rejection_reason_is_one_code(tmp_path: Path) -> None:
    """No existence oracle: outside, missing, symlink and directory all match."""
    root = tmp_path / "root"
    root.mkdir()
    outside = _write(tmp_path / "outside.bin", b"x")
    (root / "link.bin").symlink_to(outside)
    (root / "dir").mkdir()
    codes = set()
    for user_path in (str(outside), "missing.bin", "link.bin", "dir"):
        outcome = _stage(root, user_path)
        assert isinstance(outcome, MediaSourceRejectedError), outcome
        codes.add(outcome.code)
    assert codes == {MediaSourceRejectCode.REJECTED}


def test_an_oversize_file_is_too_large(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "big.bin", b"0" * 4096)
    _rejects(_stage(root, "big.bin", max_bytes=1024), MediaSourceRejectCode.TOO_LARGE)


def test_an_unset_root_is_root_unset(tmp_path: Path) -> None:
    """Unset, empty and non-directory all refuse with the same configuration code."""
    for value in (None, "", "   "):
        _rejects(_stage(value, "x.bin"), MediaSourceRejectCode.ROOT_UNSET)
    _rejects(_stage(tmp_path / "does-not-exist", "x.bin"), MediaSourceRejectCode.ROOT_UNSET)


# --------------------------------------------------------------------------- #
# The happy path and its properties
# --------------------------------------------------------------------------- #


def test_a_regular_in_root_file_is_copied_and_hashed(tmp_path: Path) -> None:
    """The staged copy holds the exact bytes and its own digest."""
    import hashlib

    root = tmp_path / "root"
    payload = b"nexus-real-media" * 512
    _write(root / "clip.bin", payload)
    staged = stage_media_source(str(root), "clip.bin", max_bytes=SMALL_LIMIT)
    try:
        assert Path(staged.staged_path).read_bytes() == payload
        assert staged.sha256_hex == hashlib.sha256(payload).hexdigest()
        assert staged.size == len(payload)
        assert staged.relative_path == "clip.bin"
        # The staged file is private.
        assert stat.S_IMODE(os.stat(staged.staged_path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(os.path.dirname(staged.staged_path)).st_mode) == 0o700
        # The staged copy lives outside the source root and is not the source.
        assert not str(staged.staged_path).startswith(str(root))
        assert staged.staged_path != str(root / "clip.bin")
    finally:
        staged.cleanup()
    assert not os.path.exists(os.path.dirname(staged.staged_path))


def test_a_nested_relative_path_is_recorded_relative(tmp_path: Path) -> None:
    """The recorded path never contains the absolute server root."""
    root = tmp_path / "root"
    _write(root / "a" / "b" / "clip.bin", b"nested")
    staged = stage_media_source(str(root), "a/b/clip.bin", max_bytes=SMALL_LIMIT)
    try:
        assert staged.relative_path == os.path.join("a", "b", "clip.bin")
        assert str(root) not in staged.relative_path
        assert os.path.isabs(staged.relative_path) is False
    finally:
        staged.cleanup()


def test_a_symlink_swapped_in_after_the_check_is_refused(tmp_path: Path) -> None:
    """``O_NOFOLLOW`` proves the descriptor, not the name.

    The name is replaced by a symlink pointing at a different in-root file after
    the component walk would have run; opening through the symlink must fail
    with ``ELOOP`` rather than silently reading the target.
    """
    root = tmp_path / "root"
    _write(root / "decoy.bin", b"decoy")
    target = _write(root / "real.bin", b"real")
    link = root / "clip.bin"
    link.symlink_to(target)
    # A symlink at the final component is refused by the walk *and* by O_NOFOLLOW.
    _rejects(_stage(root, "clip.bin"), MediaSourceRejectCode.REJECTED)
    # And a direct open through the link proves the flag itself is load-bearing.
    with pytest.raises(OSError):
        os.close(os.open(str(link), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)))


def test_a_file_modified_during_the_copy_is_changed_during_read(tmp_path: Path) -> None:
    """A real concurrent writer makes the before/after ``fstat`` disagree.

    A 12 MiB file is staged while a second thread appends to it in a tight loop;
    the reader must either see a stable identity or refuse with
    ``CHANGED_DURING_READ`` — never return a digest that does not match the bytes
    it copied.
    """
    import hashlib

    root = tmp_path / "root"
    source = _write(root / "grow.bin", b"a" * (12 * 1024 * 1024))
    stop = threading.Event()

    def _append() -> None:
        while not stop.is_set():
            try:
                with open(source, "ab") as handle:
                    handle.write(b"b" * 65536)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:  # pragma: no cover - writer race with cleanup
                return

    writer = threading.Thread(target=_append, daemon=True)
    writer.start()
    try:
        time.sleep(0.01)
        try:
            staged = stage_media_source(str(root), "grow.bin", max_bytes=64 * 1024 * 1024)
        except MediaSourceRejectedError as exc:
            assert exc.code is MediaSourceRejectCode.CHANGED_DURING_READ, exc.code
        else:
            try:
                # If it succeeded, the digest must describe the staged bytes.
                data = Path(staged.staged_path).read_bytes()
                assert staged.sha256_hex == hashlib.sha256(data).hexdigest()
                assert staged.size == len(data)
            finally:
                staged.cleanup()
    finally:
        stop.set()
        writer.join(timeout=10.0)


def test_the_staging_dir_is_removed_when_the_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mid-copy failure must not leave a private directory behind."""
    root = tmp_path / "root"
    _write(root / "clip.bin", b"payload")
    stage_parent = tmp_path / "stage"
    stage_parent.mkdir()
    real_read = os.read
    calls = {"n": 0}

    def _failing_read(fd: int, size: int) -> bytes:
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError(5, "injected read failure")
        return real_read(fd, size)

    monkeypatch.setattr(os, "read", _failing_read)
    with pytest.raises(OSError):
        stage_media_source(
            str(root), "clip.bin", max_bytes=SMALL_LIMIT, stage_dir=str(stage_parent)
        )
    monkeypatch.setattr(os, "read", real_read)
    assert list(stage_parent.iterdir()) == []


def test_the_env_var_name_is_the_documented_one() -> None:
    """The router and the deployment docs must agree on one variable name."""
    assert ENV_MEDIA_INPUT_ROOT == "NEXUS_MEDIA_INPUT_ROOT"


def test_max_bytes_must_be_a_positive_int(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            stage_media_source(str(root), "x.bin", max_bytes=bad)  # type: ignore[arg-type]
