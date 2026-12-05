"""Authorized input root and TOCTOU-safe staging for the real-media slice.

Defect **FS-1** (remediation v3.13.0).  Before this module the slice accepted
any ``source_path`` the caller sent: probe on unmodified main showed
``POST /execute {"source_path": "/etc/hostname"}`` reading that file and echoing
its path back in a ``400`` body.  There was no authorized root, no symlink
refusal and no defence against the file changing between the ``lstat``, the hash
and the decode.

The contract implemented here:

* **One root, named by the deployment** (``NEXUS_MEDIA_INPUT_ROOT``).  An unset,
  missing or non-directory root is *not* "allow everything": the caller gets
  ``ROOT_UNSET`` and the router answers ``503``.
* **Containment is textual *and* physical.**  The candidate is
  ``normpath(join(realpath(root), user_path))`` and must satisfy
  ``commonpath([root_real, candidate]) == root_real``; then every path component
  below the root is ``lstat``-ed and any symlink is refused.  An absolute
  ``user_path`` is joined as-is, so the containment check rejects it.
* **No existence oracle.**  Outside-root, missing, symlink, wrong-type and
  permission-denied all raise the *same* :class:`MediaSourceRejected` code, and
  the router renders all of them as one fixed ``422 {"code": "SOURCE_REJECTED"}``.
* **The bytes that are hashed are the bytes that are decoded.**  The source is
  opened once with ``O_NOFOLLOW`` (plus ``O_NONBLOCK`` so a FIFO can never
  block the worker), streamed into a private ``0600`` staging file while SHA-256
  is computed, and the file's identity/metadata is compared before and after the
  copy.  Anything that moved is ``CHANGED_DURING_READ``.  Callers decode *only*
  the staged copy, so replacing the original after the copy cannot change what
  was measured.

There is no ``dir_fd``/``O_DIRECTORY`` plumbing on purpose (the repository's
Python 3.10 floor rule bans ``dir_fd``); the component walk plus ``O_NOFOLLOW``
is the equivalent guarantee.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from enum import Enum
from typing import Final

__all__ = [
    "INPUT_ROOT_ENV",
    "MediaSourceRejected",
    "MediaSourceRejectCode",
    "StagedSource",
    "discard_staged_source",
    "stage_media_source",
]

#: The deployment names the only directory tree a request may read from.
INPUT_ROOT_ENV: Final[str] = "NEXUS_MEDIA_INPUT_ROOT"

_CHUNK: Final[int] = 1024 * 1024


class MediaSourceRejectCode(str, Enum):
    """Why a source was refused.  Only ``ROOT_UNSET`` is distinguishable publicly."""

    ROOT_UNSET = "ROOT_UNSET"
    REJECTED = "REJECTED"
    TOO_LARGE = "TOO_LARGE"
    CHANGED_DURING_READ = "CHANGED_DURING_READ"


class MediaSourceRejected(Exception):
    """A refused input path.

    ``code`` is for the server's own logs and tests.  The HTTP surface collapses
    every value into one fixed body so a caller cannot use the difference as an
    existence oracle.
    """

    def __init__(self, code: MediaSourceRejectCode, message: str = "") -> None:
        super().__init__(message or code.value)
        self.code = code


@dataclass(frozen=True)
class StagedSource:
    """A private copy of the caller's input, plus what was measured from it.

    The directory holding ``staged_path`` belongs to the caller for the lifetime
    of the decode and must be removed with :func:`discard_staged_source` once the
    bytes have been consumed.  Every *failure* path inside
    :func:`stage_media_source` removes it before raising, so a refused request
    never leaves a copy of the input on disk.
    """

    staged_path: str
    sha256_hex: str
    size: int
    st_dev: int
    st_ino: int
    #: The caller's path, relative to the authorized root.  Never absolute.
    relative_path: str = ""
    #: The private directory that holds ``staged_path`` (0600 file, 0700 dir).
    staging_dir: str = ""


def discard_staged_source(staged: StagedSource) -> None:
    """Remove the private staging directory of a consumed source (idempotent)."""
    if staged.staging_dir and os.path.isdir(staged.staging_dir):
        shutil.rmtree(staged.staging_dir, ignore_errors=True)


def _contained_relative(root_real: str, user_path: str) -> str:
    """Return ``user_path`` relative to ``root_real`` or raise ``REJECTED``."""
    if not user_path:
        raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "empty source path")
    candidate = os.path.normpath(os.path.join(root_real, user_path))
    try:
        common = os.path.commonpath([root_real, candidate])
    except ValueError as exc:  # different drives / mixed absolute-relative
        raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "outside root") from exc
    if common != root_real or candidate == root_real:
        raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "outside root")
    relative = os.path.relpath(candidate, root_real)
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "outside root")
    return relative


def _reject_symlink_components(root_real: str, relative: str) -> str:
    """Walk every component below the root; a symlink anywhere is ``REJECTED``."""
    walked = root_real
    for part in relative.split(os.sep):
        walked = os.path.join(walked, part)
        try:
            info = os.lstat(walked)
        except OSError as exc:
            raise MediaSourceRejected(
                MediaSourceRejectCode.REJECTED, "unreadable component"
            ) from exc
        if stat.S_ISLNK(info.st_mode):
            raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "symlink component")
    return os.path.join(root_real, relative)


def _open_verified(candidate: str, max_bytes: int) -> tuple[int, os.stat_result]:
    """Open ``candidate`` without following links and prove it is a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    # ``O_NONBLOCK`` makes a FIFO return immediately instead of blocking the
    # worker forever; it has no effect on a regular file, whose fstat below is
    # still the authority.
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(candidate, flags)
    except (FileNotFoundError, NotADirectoryError, PermissionError, IsADirectoryError) as exc:
        raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "unopenable source") from exc
    except OSError as exc:
        # ELOOP (symlink raced in after the component walk) lands here.
        raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "unopenable source") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "not a regular file")
        if info.st_size > max_bytes:
            raise MediaSourceRejected(MediaSourceRejectCode.TOO_LARGE, "source too large")
        if info.st_size <= 0:
            raise MediaSourceRejected(MediaSourceRejectCode.REJECTED, "empty source")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, info


def _copy_and_hash(descriptor: int, target: str, max_bytes: int) -> tuple[str, int]:
    """Stream the open descriptor into ``target`` (0600), hashing as we go."""
    digest = hashlib.sha256()
    written = 0
    out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.fchmod(out, 0o600)
        except (AttributeError, OSError):  # pragma: no cover - platform dependent
            pass
        while True:
            chunk = os.read(descriptor, _CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                raise MediaSourceRejected(MediaSourceRejectCode.TOO_LARGE, "source too large")
            digest.update(chunk)
            os.write(out, chunk)
        os.fsync(out)
    finally:
        os.close(out)
    return digest.hexdigest(), written


def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_size, info.st_mtime_ns, info.st_ino, info.st_dev)


def stage_media_source(
    root: str | None,
    user_path: str,
    *,
    max_bytes: int,
    stage_dir: str,
) -> StagedSource:
    """Copy one authorized input into ``stage_dir`` and measure *that* copy.

    Raises :class:`MediaSourceRejected` with ``ROOT_UNSET`` when ``root`` is
    unset or not a directory, and with a ``REJECTED``/``TOO_LARGE``/
    ``CHANGED_DURING_READ`` code otherwise.  Any failure removes the staging
    directory before raising; on success the caller owns it and must call
    :func:`discard_staged_source` after decoding.
    """
    if not root or not str(root).strip():
        raise MediaSourceRejected(MediaSourceRejectCode.ROOT_UNSET, "input root is not configured")
    root_real = os.path.realpath(str(root))
    if not os.path.isdir(root_real):
        raise MediaSourceRejected(MediaSourceRejectCode.ROOT_UNSET, "input root is not a directory")

    relative = _contained_relative(root_real, user_path)
    candidate = _reject_symlink_components(root_real, relative)

    parent = os.path.dirname(os.path.abspath(stage_dir))
    os.makedirs(parent, exist_ok=True)
    staging = tempfile.mkdtemp(prefix="nx-media-stage-", dir=parent)
    try:
        os.chmod(staging, 0o700)
    except OSError:  # pragma: no cover - platform dependent
        pass
    try:
        descriptor, before = _open_verified(candidate, max_bytes)
        try:
            target = os.path.join(staging, "source.bin")
            sha256_hex, size = _copy_and_hash(descriptor, target, max_bytes)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if _identity(before) != _identity(after):
            raise MediaSourceRejected(
                MediaSourceRejectCode.CHANGED_DURING_READ, "source changed while it was read"
            )
        return StagedSource(
            staged_path=target,
            sha256_hex=sha256_hex,
            size=size,
            st_dev=before.st_dev,
            st_ino=before.st_ino,
            relative_path=relative,
            staging_dir=staging,
        )
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
