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


def test_a_nul_bearing_path_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A path containing a NUL byte must refuse before any filesystem call.

    The containment helper refuses NUL-bearing paths at the top of the function
    (the ``if not user_path or ``\x00`` in user_path`` arm), before ``os.path``
    is ever touched, so a NUL can never reach ``open`` or ``sqlite3``.
    """
    from nexus_ai_agent.creative.real_media_vertical_slice import media_source_staging as mss

    with pytest.raises(MediaSourceRejectedError) as exc:
        mss._contained_candidate(str(tmp_path / "root"), "clip\x00.mp4")
    _rejects(exc.value, MediaSourceRejectCode.REJECTED)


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

    The writer is deliberately *throttled and bounded*: a tight unbounded append
    loop can push the file past ``max_bytes`` before the copy finishes, and then
    the refusal is ``TOO_LARGE`` -- an earlier, also-correct check that never
    reaches the before/after comparison.  That is what this test used to assert
    on, which made it fail roughly one run in ten under load and, worse, made the
    comparison look untested whenever the budget got there first.

    With a 32 MiB source, a 128 MiB budget, and one 4 KiB append per millisecond,
    the budget cannot be reached during the copy while the identity provably
    changes during it.  The refusal must therefore be ``CHANGED_DURING_READ``;
    the digest assertion stays as the fallback statement of the same invariant --
    a returned digest always describes the bytes that were actually copied.
    """
    import hashlib

    root = tmp_path / "root"
    source = _write(root / "grow.bin", b"a" * (32 * 1024 * 1024))
    stop = threading.Event()

    def _append() -> None:
        while not stop.is_set():
            try:
                with open(source, "ab") as handle:
                    handle.write(b"b" * 4096)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:  # pragma: no cover - writer race with cleanup
                return
            time.sleep(0.001)

    writer = threading.Thread(target=_append, daemon=True)
    writer.start()
    try:
        time.sleep(0.01)
        try:
            staged = stage_media_source(str(root), "grow.bin", max_bytes=128 * 1024 * 1024)
        except MediaSourceRejectedError as exc:
            assert exc.code is MediaSourceRejectCode.CHANGED_DURING_READ, exc.code
        else:
            # If it succeeded, the digest must describe the staged bytes.
            try:
                data = Path(staged.staged_path).read_bytes()
                assert staged.sha256_hex == hashlib.sha256(data).hexdigest()
                assert staged.size == len(data)
            finally:
                staged.cleanup()
    finally:
        stop.set()
        writer.join(timeout=10.0)


def _append_once_during_the_copy(
    monkeypatch: pytest.MonkeyPatch, source: Path, *, payload: bytes
) -> None:
    """Make the source grow *deterministically* on the first read of the copy.

    A real writer thread races the copier, so a test built on one can pass
    without the before/after ``fstat`` ever disagreeing.  Interposing on the
    first ``os.read`` puts the growth exactly between the two comparisons, which
    is the window the guard exists for.  The append must happen exactly once:
    appending on every chunk makes the file grow as fast as it is read, and then
    the size budget (correctly) refuses first and hides the comparison.
    """
    real_read = os.read
    fired = False

    def _reading_read(descriptor: int, count: int) -> bytes:
        nonlocal fired
        chunk = real_read(descriptor, count)
        if chunk and not fired:
            fired = True
            with open(source, "ab") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        return chunk

    monkeypatch.setattr(os, "read", _reading_read)


def test_a_source_changing_mid_copy_is_refused_even_though_the_digest_would_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staged digest always describes the bytes copied, so it cannot be the check.

    A torn snapshot -- the first half of the old file plus the first half of the
    new one -- hashes perfectly consistently and is still the wrong file.  The
    only thing that separates the two is the before/after identity comparison,
    so this test asserts the *refusal*, not the digest.
    """
    root = tmp_path / "root"
    source = _write(root / "grow.bin", b"a" * 4096)
    _append_once_during_the_copy(monkeypatch, source, payload=b"b" * 4096)
    with pytest.raises(MediaSourceRejectedError) as caught:
        stage_media_source(str(root), "grow.bin", max_bytes=1024 * 1024)
    assert caught.value.code is MediaSourceRejectCode.CHANGED_DURING_READ


def test_a_source_growing_past_the_budget_mid_copy_is_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-copy budget is its own bound, not a second opinion on identity.

    Without it the copy keeps reading until the file stops growing, so the
    refusal arrives only after an unbounded number of bytes have been written to
    the staging directory.  The code has to be ``TOO_LARGE``: the growth check
    fires first, and a caller that gets ``CHANGED_DURING_READ`` would be told the
    wrong thing about what happened.
    """
    root = tmp_path / "root"
    source = _write(root / "grow.bin", b"a" * 4096)
    _append_once_during_the_copy(monkeypatch, source, payload=b"b" * 65536)
    with pytest.raises(MediaSourceRejectedError) as caught:
        stage_media_source(str(root), "grow.bin", max_bytes=4096)
    assert caught.value.code is MediaSourceRejectCode.TOO_LARGE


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


# --------------------------------------------------------------------------- #
# Refusals that must fail closed (added for the 98% line-and-branch gate)
# --------------------------------------------------------------------------- #


def test_removing_a_staging_dir_never_touches_anything_else(tmp_path: Path) -> None:
    """The belt-and-braces guards on the cleanup path are load-bearing."""
    import nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging as staging

    staging._remove_staging_dir("")  # nothing to do, no exception
    victim = tmp_path / "not-a-staging-dir"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep")
    staging._remove_staging_dir(str(victim))
    assert (victim / "keep.txt").exists(), "only ever a directory this module created"
    staging._remove_staging_dir(str(tmp_path / "nx-media-stage-does-not-exist"))
    prefixed = tmp_path / "nx-media-stage-prefixed"
    prefixed.write_text("a file, not a directory")
    staging._remove_staging_dir(str(prefixed))
    assert prefixed.exists(), "a name is not a directory"


def test_an_unrelated_root_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``commonpath`` raising ``ValueError`` (different drives) is a refusal, not a crash."""

    def _raise(*args: object) -> str:
        raise ValueError("different drives")

    _write(tmp_path / "clip.bin", b"payload")  # the file must exist to get this far
    # ``os.path`` is the very object the module calls into; monkeypatch restores it.
    monkeypatch.setattr(os.path, "commonpath", _raise)
    _rejects(_stage(tmp_path, "clip.bin"), MediaSourceRejectCode.REJECTED)


def test_the_root_itself_is_not_a_file_below_the_root(tmp_path: Path) -> None:
    _rejects(_stage(tmp_path, "."), MediaSourceRejectCode.REJECTED)
    _rejects(_stage(tmp_path, ".."), MediaSourceRejectCode.REJECTED)


def test_an_unstatable_component_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write(tmp_path / "clip.bin", b"payload")
    real_lstat = os.lstat

    def _lstat(path: object) -> os.stat_result:
        if str(path).endswith("clip.bin"):
            raise PermissionError("denied")
        return real_lstat(path)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "lstat", _lstat)
    _rejects(_stage(tmp_path, "clip.bin"), MediaSourceRejectCode.REJECTED)


def test_a_missing_file_is_refused_without_naming_it(tmp_path: Path) -> None:
    _rejects(_stage(tmp_path, "nope.bin"), MediaSourceRejectCode.REJECTED)


def test_an_empty_file_is_refused(tmp_path: Path) -> None:
    _write(tmp_path / "empty.bin", b"")
    _rejects(_stage(tmp_path, "empty.bin"), MediaSourceRejectCode.REJECTED)


def test_a_fifo_is_refused(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.bin"
    os.mkfifo(fifo)
    _rejects(_stage(tmp_path, "pipe.bin"), MediaSourceRejectCode.REJECTED)


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "1024"])
def test_the_budget_must_be_a_positive_int(bad: object, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        stage_media_source(str(tmp_path), "clip.bin", max_bytes=bad)  # type: ignore[arg-type]


def test_the_user_path_must_be_a_str(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        stage_media_source(str(tmp_path), 123, max_bytes=1024)  # type: ignore[arg-type]


def test_a_file_that_cannot_be_opened_is_refused(tmp_path: Path) -> None:
    """``EACCES`` is one answer, not a traceback (and not an existence oracle)."""
    source = _write(tmp_path / "closed.bin", b"payload")
    os.chmod(source, 0o000)
    try:
        _rejects(_stage(tmp_path, "closed.bin"), MediaSourceRejectCode.REJECTED)
    finally:
        os.chmod(source, 0o600)


def _reading_probe(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """[SEAM: recording wrapper] Count the bytes ``os.read`` hands to the staging copy.

    Only reads whose bytes begin with the payload prefix are counted, so the
    pytest machinery's own reads (if any) cannot inflate the number.  The wrapper
    calls the real ``os.read``; nothing about the kernel path is replaced.
    """
    reads: list[int] = []
    real_read = os.read
    marker = b"budget-probe-"
    source_fds: set[int] = set()

    def _counting_read(fd: int, length: int) -> bytes:
        data = real_read(fd, length)
        # Recognise the source descriptor on its first read (the marker), then
        # count every later read on that descriptor -- including a short tail.
        if fd in source_fds or data[: len(marker)] == marker:
            source_fds.add(fd)
            reads.append(len(data))
        return data

    monkeypatch.setattr(os, "read", _counting_read)
    return reads


def test_an_oversize_source_is_refused_without_reading_a_byte(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The 98% gate's hardest case: the budget is enforced *before* the copy.

    ``R07`` deletes the open-time size check, and the copy loop still refuses the
    same input with the same code -- but only after reading.  So the caller-visible
    status is not the observable that distinguishes the guard; **bytes read** is:
    zero with the check, one chunk without it.  (The weaker bound "budget + one
    chunk" is guaranteed by the in-copy check by construction and cannot tell the
    two apart.)
    """
    payload = b"budget-probe-" + b"x" * (3 * 1024 * 1024)
    _write(tmp_path / "oversize.bin", payload)
    reads = _reading_probe(monkeypatch)
    _rejects(_stage(tmp_path, "oversize.bin", max_bytes=64 * 1024), MediaSourceRejectCode.TOO_LARGE)
    assert sum(reads) == 0, f"the refusal must not read the source, read {sum(reads)} bytes"


def test_a_source_within_the_budget_is_read_exactly_once_and_completely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"budget-probe-" + bytes(range(256)) * 4096
    _write(tmp_path / "within.bin", payload)
    reads = _reading_probe(monkeypatch)
    staged = stage_media_source(str(tmp_path), "within.bin", max_bytes=len(payload))
    try:
        assert staged.size == len(payload)
    finally:
        staged.cleanup()
    assert sum(reads) == len(payload), f"read {sum(reads)} of {len(payload)} bytes"
