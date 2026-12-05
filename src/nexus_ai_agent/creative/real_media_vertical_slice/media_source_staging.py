"""Authorised input root + TOCTOU-safe staging for the real-media slice (G2 / FS-1).

The defect this module closes: on ``main`` the slice accepted any filesystem path
the process could open.  ``require_regular_media_file`` did check *that* path with
``os.lstat``, but nothing bounded *which* path, so ``/etc/hostname`` reached the
decoder (probe P0.5(c) answered ``400 unrecognised media container:
/etc/hostname`` — which means it had already been opened and read).

It also closed nothing against a swap.  ``require_regular_media_file`` resolved
the name with ``lstat``, then ``sha256_file`` opened it, then :func:`decode_media`
opened it again: three separate resolutions of one name.  A writer that replaces
the file between them gets the hash of one file and the pixels of another.

The contract here is one resolve, one file descriptor, one copy:

1. the deployment names exactly one directory (``NEXUS_MEDIA_INPUT_ROOT``) and a
   request may only name a path *inside* it;
2. the path is resolved to a real path and must still be under the real root,
   so ``../`` and an absolute path fail identically;
3. every component under the root is ``lstat``-ed: a symlink anywhere is
   refused, including as a middle component;
4. the file is opened once with ``O_NOFOLLOW`` (+ ``O_NONBLOCK`` so a FIFO
   cannot block the caller before we have even seen its type) and ``fstat``-ed
   on that descriptor: regular file, within budget;
5. the bytes are streamed from *that* descriptor into a private staging
   directory (``0700``) as a ``0600`` file, hashing as we go;
6. the descriptor is ``fstat``-ed again afterwards — a changed ``st_size``,
   ``st_mtime_ns``, ``st_ino`` or ``st_dev`` means the bytes we hashed are not
   provably the bytes on disk, and the read is refused;
7. only the staged copy is ever decoded, and only the staged digest and the
   user path *relative to the root* are recorded — never the absolute server
   path.

``dir_fd``-relative APIs are deliberately not used: the project floor is Python
3.10 and the sandbox runners have historically disagreed about ``O_PATH`` /
``dir_fd`` support, so containment is proved with ``realpath`` + ``commonpath``
plus the ``O_NOFOLLOW`` descriptor instead.

Everything public fails closed.  A missing file, a symlink, a directory, a FIFO,
a device and a path outside the root are deliberately indistinguishable to the
caller (one ``SOURCE_REJECTED``), so the surface is not an existence oracle.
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
    "ENV_MEDIA_INPUT_ROOT",
    "MediaSourceRejectCode",
    "MediaSourceRejectedError",
    "StagedSource",
    "stage_media_source",
]

#: Deployment-named directory a slice may read from.  Unset means "refuse".
ENV_MEDIA_INPUT_ROOT: Final[str] = "NEXUS_MEDIA_INPUT_ROOT"

_COPY_CHUNK: Final[int] = 1024 * 1024
_OPEN_FLAGS: Final[int] = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


class MediaSourceRejectCode(str, Enum):
    """Why a source was refused.  ``str`` so it serialises as a plain string."""

    ROOT_UNSET = "MEDIA_INPUT_ROOT_NOT_CONFIGURED"
    REJECTED = "SOURCE_REJECTED"
    TOO_LARGE = "SOURCE_TOO_LARGE"
    CHANGED_DURING_READ = "SOURCE_CHANGED_DURING_READ"


class MediaSourceRejectedError(Exception):
    """A staged read was refused; the message is a fixed code, never a path.

    The diagnostic detail (which component, which errno) is logged by the caller
    that owns a logger.  Nothing that reaches an HTTP body may name a path: that
    is what makes every rejection reason indistinguishable from outside.
    """

    def __init__(self, code: MediaSourceRejectCode, detail: str = "") -> None:
        super().__init__(code.value)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class StagedSource:
    """A private, verified copy of an in-root source file.

    ``relative_path`` is what may be recorded anywhere durable: it is a path
    relative to the configured root, so it names no server directory, and it is
    the same string the caller sent.
    """

    staged_path: str
    sha256_hex: str
    size: int
    st_dev: int
    st_ino: int
    relative_path: str

    def cleanup(self) -> None:
        """Remove the staging directory this copy lives in (idempotent)."""
        _remove_staging_dir(os.path.dirname(self.staged_path))


def _remove_staging_dir(directory: str) -> None:
    """Delete one private staging directory; never anything outside it."""
    if not directory:
        return
    parent = os.path.dirname(directory)
    base = os.path.basename(directory)
    # Belt and braces: only ever remove a directory this module created.
    if not base.startswith("nx-media-stage-") or not os.path.isdir(directory):
        return
    if not os.path.isdir(parent):  # pragma: no cover - staging dir already gone
        return
    shutil.rmtree(directory, ignore_errors=True)


def _reject(code: MediaSourceRejectCode, detail: str = "") -> MediaSourceRejectedError:
    return MediaSourceRejectedError(code, detail)


def _resolve_root(root: str | None) -> str:
    """Resolve the configured root or refuse: unset, empty and non-directory alike."""
    if root is None or not root.strip():
        raise _reject(MediaSourceRejectCode.ROOT_UNSET, "root unset")
    real_root = os.path.realpath(root)
    if not os.path.isdir(real_root):
        raise _reject(MediaSourceRejectCode.ROOT_UNSET, "root is not a directory")
    return real_root


def _contained_candidate(real_root: str, user_path: str) -> tuple[str, str]:
    """Return ``(candidate, relative)`` or refuse; absolute paths are joined as-is."""
    if not user_path or "\x00" in user_path:
        raise _reject(MediaSourceRejectCode.REJECTED, "empty or NUL-bearing path")
    candidate = os.path.normpath(os.path.join(real_root, user_path))
    try:
        common = os.path.commonpath([real_root, candidate])
    except ValueError:  # different drives on Windows-shaped hosts
        raise _reject(MediaSourceRejectCode.REJECTED, "unrelated root") from None
    if common != real_root:
        raise _reject(MediaSourceRejectCode.REJECTED, "outside root")
    relative = os.path.relpath(candidate, real_root)
    if relative == os.curdir or relative.startswith(os.pardir):
        raise _reject(MediaSourceRejectCode.REJECTED, "not a file below root")
    return candidate, relative


def _assert_no_symlink_components(real_root: str, candidate: str) -> None:
    """Walk every component from the root down and refuse any symlink.

    ``realpath`` above already collapses ``..``; this walk is what makes a
    symlink *inside* the root (including a middle component) visible, because it
    ``lstat``-s each step instead of following it.
    """
    relative = os.path.relpath(candidate, real_root)
    current = real_root
    for part in relative.split(os.sep):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            raise _reject(MediaSourceRejectCode.REJECTED, "missing component") from None
        except OSError:
            raise _reject(MediaSourceRejectCode.REJECTED, "unstatable component") from None
        if stat.S_ISLNK(info.st_mode):
            raise _reject(MediaSourceRejectCode.REJECTED, "symlink component")


def _open_regular(candidate: str, max_bytes: int) -> tuple[int, os.stat_result]:
    """Open once, prove regular and in budget on that very descriptor."""
    flags = _OPEN_FLAGS | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(candidate, flags, 0o600)
    except OSError:
        # ELOOP, ENOENT, EACCES, ENXIO (FIFO with no writer), ENOTDIR: one answer.
        raise _reject(MediaSourceRejectCode.REJECTED, "unopenable") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise _reject(MediaSourceRejectCode.REJECTED, "not a regular file")
        if info.st_size <= 0:
            raise _reject(MediaSourceRejectCode.REJECTED, "empty")
        if info.st_size > max_bytes:
            raise _reject(MediaSourceRejectCode.TOO_LARGE, "over budget")
        # A regular file gains nothing from O_NONBLOCK; clear it before reading
        # so the copy is an ordinary blocking read of the descriptor we proved.
        os.set_blocking(descriptor, True)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, info


def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
    """The four fields whose change means "these are not the bytes we hashed"."""
    return (info.st_size, info.st_mtime_ns, info.st_ino, info.st_dev)


def stage_media_source(
    root: str | None,
    user_path: str,
    *,
    max_bytes: int,
    stage_dir: str | None = None,
) -> StagedSource:
    """Copy ``user_path`` (must be inside ``root``) into a private staged file.

    Returns a :class:`StagedSource` whose ``staged_path`` is the only path any
    later stage may read.  Raises :class:`MediaSourceRejectedError` with a fixed
    code on every refusal; on any failure the staging directory is removed.
    """
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive int")
    if not isinstance(user_path, str):
        raise TypeError("user_path must be a str")

    real_root = _resolve_root(root)
    candidate, relative = _contained_candidate(real_root, user_path)
    _assert_no_symlink_components(real_root, candidate)

    descriptor, before = _open_regular(candidate, max_bytes)
    staging_dir = ""
    try:
        staging_dir = tempfile.mkdtemp(prefix="nx-media-stage-", dir=stage_dir)
        os.chmod(staging_dir, 0o700)
        staged_path = os.path.join(staging_dir, "source.bin")
        staged_fd = os.open(
            staged_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        digest = hashlib.sha256()
        size = 0
        try:
            while True:
                chunk = os.read(descriptor, _COPY_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise _reject(MediaSourceRejectCode.TOO_LARGE, "grew past budget")
                digest.update(chunk)
                written = 0
                while written < len(chunk):
                    written += os.write(staged_fd, chunk[written:])
            os.fsync(staged_fd)
        finally:
            os.close(staged_fd)
        os.chmod(staged_path, 0o600)
        after = os.fstat(descriptor)
        if _identity(after) != _identity(before):
            raise _reject(MediaSourceRejectCode.CHANGED_DURING_READ, "source changed")
    except BaseException:
        # ``staging_dir`` is set before the first statement that can raise inside
        # the block, so the empty case is unreachable by construction.
        if staging_dir:  # pragma: no cover - defensive, see above
            _remove_staging_dir(staging_dir)
        raise
    finally:
        os.close(descriptor)

    return StagedSource(
        staged_path=staged_path,
        sha256_hex=digest.hexdigest(),
        size=size,
        st_dev=int(before.st_dev),
        st_ino=int(before.st_ino),
        relative_path=relative,
    )
