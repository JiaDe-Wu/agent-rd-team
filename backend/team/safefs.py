"""File steps of the backend in places a role session can write, none of which follows a link a session put there.

The role sessions work unattended and can write the run's worktrees, the app's work folder (``WORK_ROOT``) and the
app's own folders. This backend runs in the gateway process, outside the sandbox, so a write, a copy or a removal
that followed a link a session left there would act on the link's target with the user's full rights. Every such step
goes through here:

- *base* is the folder the file belongs to. It is opened as it is; below it, every folder is opened without following
  a link, so the path, resolved, stays inside *base*. A link (or something that is not a folder) on the way is refused
  with :class:`UnsafePath`, and so is a path that is not lexically below *base* or has a ``..`` in it.
- A file is written to a temporary file with an unguessable name beside it and renamed into place: a link at the
  file's name is replaced, its target is never opened. An append opens the file without following a link.
- A copy reads each file without following a link and leaves links out: their targets are never copied.
- A removal walks the folder by descriptor and removes a link as a link; a link at the folder itself is refused.

Reads go through here too where a value read back could come from a link (the JSON files a run reads from its
worktree, the lessons file): a link there reads as a file that cannot be used. The app's own folders and files a run
or the setup copies or reads (the demo template, a starter, the spec packs, the team file, the task template, the
standards and roster files, the rule documents and the member templates) are reached from the app folder as *base*.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
from pathlib import Path, PurePath
from typing import Iterator

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC  # NONBLOCK: a FIFO in a file's place does not hang the open


class UnsafePath(OSError):
    """The step was refused: a link, or something other than what the step expects, is on the path."""


def _parts(base: Path, path: Path) -> list[str]:
    try:
        rel = PurePath(path).relative_to(PurePath(base))
    except ValueError:
        raise UnsafePath(errno.EXDEV, f"{path} is not inside {base}") from None
    parts = list(rel.parts)
    if any(p in ("", ".", "..") for p in parts):
        raise UnsafePath(errno.EINVAL, f"{path} is not a plain path inside {base}")
    return parts


def _open_dir(name: str, dir_fd: int | None, where: str) -> int:
    try:
        return os.open(name, _DIR, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
            raise UnsafePath(exc.errno, f"{where} is a link or not a folder") from None
        raise


@contextlib.contextmanager
def _dir(base: Path, parts: list[str], create: bool = False) -> Iterator[int]:
    """A descriptor of ``base/parts…``, reached without following a link below *base* (*create*: made where missing)."""
    if create:
        os.makedirs(base, exist_ok=True)
    fd = os.open(str(base), os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        at = Path(base)
        for name in parts:
            at = at / name
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o777, dir_fd=fd)
            nfd = _open_dir(name, fd, str(at))
            os.close(fd)
            fd = nfd
        yield fd
    finally:
        os.close(fd)


def _leaf(base: Path, path: Path) -> tuple[list[str], str]:
    parts = _parts(base, path)
    if not parts:
        raise UnsafePath(errno.EINVAL, f"{path} names the folder itself, not a file in it")
    return parts[:-1], parts[-1]


def check_dirs(base: Path, path: Path) -> None:
    """Refuse (:class:`UnsafePath`) when a link, or something other than a folder, is at *path* or on the way to it
    from *base*. A folder that is not there (yet) is fine."""
    try:
        with _dir(base, _parts(base, path)):
            pass
    except FileNotFoundError:
        pass


def is_dir(base: Path, path: Path) -> bool:
    """Whether *path* is a folder reached from *base* without following a link (False when it is not there); a link,
    or something other than a folder, at *path* or on the way to it is refused (:class:`UnsafePath`)."""
    try:
        with _dir(base, _parts(base, path)):
            return True
    except FileNotFoundError:
        return False


def make_dirs(base: Path, path: Path) -> None:
    """*path* and the folders above it up to *base*, made where missing; a link on the way is refused."""
    with _dir(base, _parts(base, path), create=True):
        pass


def _write_tmp(fd: int, name: str, data: bytes, mode: int = 0o666) -> str:
    tmp = f".{name[:80]}.{secrets.token_hex(8)}.tmp"
    out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC, mode, dir_fd=fd)
    try:
        with os.fdopen(out, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=fd)
        raise
    return tmp


def write_bytes(base: Path, path: Path, data: bytes, *, make_parents: bool = True) -> None:
    """*path* holds *data*: written beside it under an unguessable name and renamed into place (a link there is
    replaced, its target is not touched)."""
    folders, name = _leaf(base, path)
    with _dir(base, folders, create=make_parents) as fd:
        tmp = _write_tmp(fd, name, data)
        try:
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=fd)
            raise


def write_text(base: Path, path: Path, text: str, *, make_parents: bool = True) -> None:
    write_bytes(base, path, text.encode("utf-8"), make_parents=make_parents)


def create_new(base: Path, path: Path, text: str) -> bool:
    """Write *path* only when nothing (not even a link) is there, atomically; True when written."""
    folders, name = _leaf(base, path)
    with _dir(base, folders, create=True) as fd:
        tmp = _write_tmp(fd, name, text.encode("utf-8"))
        try:
            os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)  # never replaces what is there
            return True
        except FileExistsError:
            return False
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=fd)


def append_text(base: Path, path: Path, text: str) -> None:
    """*text* appended to the regular file *path* (made when missing), opened without following a link."""
    folders, name = _leaf(base, path)
    with _dir(base, folders, create=True) as fd:
        try:
            out = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC, 0o666, dir_fd=fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENXIO, errno.EISDIR):
                raise UnsafePath(exc.errno, f"{path} is a link or not a file") from None
            raise
        with os.fdopen(out, "ab") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise UnsafePath(errno.EINVAL, f"{path} is not a file")
            fh.write(text.encode("utf-8"))


def read_bytes(base: Path, path: Path, limit: int = 20_000_000) -> bytes:
    """The regular file *path*, opened without following a link (``FileNotFoundError`` when it is not there)."""
    folders, name = _leaf(base, path)
    with _dir(base, folders) as fd:
        try:
            src = os.open(name, _READ, dir_fd=fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise UnsafePath(exc.errno, f"{path} is a link") from None
            raise
        with os.fdopen(src, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise UnsafePath(errno.EINVAL, f"{path} is not a file")
            return fh.read(limit)


def read_text(base: Path, path: Path, limit: int = 20_000_000) -> str:
    return read_bytes(base, path, limit).decode("utf-8")


def lexists(base: Path, path: Path) -> bool:
    """Whether anything (a link included) is at *path*; a link on the way to it is refused."""
    folders, name = _leaf(base, path)
    try:
        with _dir(base, folders) as fd:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:  # it, or a folder on the way, is not there
        return False
    return True


def unlink(base: Path, path: Path) -> None:
    """*path* removed when it is there (a link is removed as a link)."""
    folders, name = _leaf(base, path)
    try:
        with _dir(base, folders) as fd:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=fd)
    except FileNotFoundError:  # a folder on the way is not there: neither is the file
        pass


def _clear(fd: int) -> None:
    with os.scandir(fd) as it:
        entries = list(it)
    for e in entries:
        if e.is_dir(follow_symlinks=False):
            sub = _open_dir(e.name, fd, e.name)
            try:
                _clear(sub)
            finally:
                os.close(sub)
            os.rmdir(e.name, dir_fd=fd)
        else:
            os.unlink(e.name, dir_fd=fd)  # a link goes as a link


def remove_tree(base: Path, path: Path) -> None:
    """The folder *path* and everything in it, walked by descriptor (a link inside is removed, never followed).
    Nothing there: nothing to do. A link, or a file, at *path* itself is refused."""
    folders, name = _leaf(base, path)
    try:
        with _dir(base, folders) as fd:
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not stat.S_ISDIR(st.st_mode):
                raise UnsafePath(errno.ENOTDIR, f"{path} is a link or not a folder: it was left alone")
            sub = _open_dir(name, fd, str(path))
            try:
                _clear(sub)
            finally:
                os.close(sub)
            os.rmdir(name, dir_fd=fd)
    except FileNotFoundError:
        return


def files(src: Path, skip: tuple[str, ...] = (), src_base: Path | None = None) -> Iterator[tuple[tuple[str, ...], bytes, int]]:
    """Every regular file under *src* as ``(relative parts, contents, mode)``, walked without following a link:
    links (and anything else that is not a file or a folder) are left out, as are entries named in *skip*.
    *src_base*: *src* is reached from there without following a link (by default *src* is opened as it is)."""
    def walk(fd: int, at: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], bytes, int]]:
        with os.scandir(fd) as it:
            entries = sorted(it, key=lambda e: e.name)
        for e in entries:
            if e.name in skip:
                continue
            if e.is_dir(follow_symlinks=False):
                sub = _open_dir(e.name, fd, "/".join(at + (e.name,)))
                try:
                    yield from walk(sub, at + (e.name,))
                finally:
                    os.close(sub)
            elif e.is_file(follow_symlinks=False):
                try:
                    f = os.open(e.name, _READ, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.EMLINK):
                        continue  # it turned into a link after the listing
                    raise
                with os.fdopen(f, "rb") as fh:
                    st = os.fstat(fh.fileno())
                    if stat.S_ISREG(st.st_mode):
                        yield at + (e.name,), fh.read(), stat.S_IMODE(st.st_mode)

    with _dir(Path(src_base) if src_base is not None else Path(src), _parts(src_base, src) if src_base is not None else []) as top:
        yield from walk(top, ())


def copy_tree(src: Path, base: Path, dst: Path, skip: tuple[str, ...] = (), src_base: Path | None = None) -> int:
    """The files under *src* into the new folder *dst* (inside *base*), links left out; returns how many files.
    *dst* must not be there yet; each file is created anew, never over something that is there."""
    if lexists(base, dst):
        raise UnsafePath(errno.EEXIST, f"{dst} is there already")
    make_dirs(base, dst)
    n = 0
    for parts, data, mode in files(src, skip, src_base):
        with _dir(base, _parts(base, dst) + list(parts[:-1]), create=True) as fd:
            out = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC, mode | 0o600, dir_fd=fd)
            with os.fdopen(out, "wb") as fh:
                fh.write(data)
        n += 1
    return n
