"""Cheap, fail-closed invalidation of cached Lean checks and live workers.

A token identifies one observed generation, not a persistent content hash. Linux
inotify watches input directories, so an unchanged token costs one nonblocking
read, not a traversal of Mathlib. A relevant mutation rebuilds the watch set to
include new packages/directories. If watches cannot be maintained, every call
returns a different token and callers must avoid reuse.
"""
import ctypes
import errno
import os
import struct
import sys
import threading
import uuid
from pathlib import Path


_EVENT = struct.Struct("iIII")
_MODIFY = 0x00000002
_ATTRIB = 0x00000004
_CLOSE_WRITE = 0x00000008
_MOVED_FROM = 0x00000040
_MOVED_TO = 0x00000080
_CREATE = 0x00000100
_DELETE = 0x00000200
_DELETE_SELF = 0x00000400
_MOVE_SELF = 0x00000800
_UNMOUNT = 0x00002000
_Q_OVERFLOW = 0x00004000
_IGNORED = 0x00008000
_ONLYDIR = 0x01000000
_MASK = (_MODIFY | _ATTRIB | _CLOSE_WRITE | _MOVED_FROM | _MOVED_TO
         | _CREATE | _DELETE | _DELETE_SELF | _MOVE_SELF)
_CONFIGS = frozenset(("lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"))
_MAX_WATCHES = 131072
_MAX_EVENT_BYTES = 4 * 1024 * 1024


def _inotify():
    if not sys.platform.startswith("linux"):
        raise OSError("inotify is unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    init = libc.inotify_init1
    init.argtypes = [ctypes.c_int]
    init.restype = ctypes.c_int
    add = libc.inotify_add_watch
    add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    add.restype = ctypes.c_int
    fd = init(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "Unable to initialize Lean input watches")
    return fd, add


def _child_mode(mode, name):
    if mode == "tree":
        return "tree"
    if mode == "project" and name == ".lake":
        return "lake"
    if mode == "lake" and name in ("build", "packages"):
        return name
    if mode == "build" and name == "lib":
        return "lib"
    if mode == "lib" and name == "lean":
        return "tree"
    if mode == "packages":
        return "project"
    if mode == "toolchain" and name in ("bin", "lib"):
        return "tree"
    return None


def _relevant(mode, name):
    return (not name or mode in ("tree", "file", "packages")
            or (mode == "project" and name in _CONFIGS)
            or (mode == "lake" and name.startswith("lakefile."))
            or _child_mode(mode, name) is not None)


class EnvironmentMonitor:
    """Observe the compiled inputs used by a fixed project and toolchain.

    Check ``token()`` before and after a verification/cache lookup. If the tokens
    differ, discard that result and retire any worker carrying the older token.
    A toolchain/configuration change also requires rebuilding the caller's launch
    configuration; this class does not change which compiler is selected.
    """

    def __init__(self, project, toolchain):
        self.project = Path(project).resolve()
        self.toolchain = Path(toolchain).resolve()
        self._namespace = uuid.uuid4().hex
        self._generation = 0
        self._lock = threading.Lock()
        self._fd = None
        self._watches = {}
        self._closed = False
        self._disabled = False
        self._refresh()

    @property
    def reusable(self):
        """Whether unchanged calls can currently share a generation token."""
        with self._lock:
            return not self._closed and not self._disabled

    def _disable(self):
        self._disabled = True
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._watches = {}

    def _refresh(self):
        # Keep the old descriptor until its replacement is fully installed.
        # There are at most two descriptors during a rebuild, one otherwise.
        new_fd = None
        try:
            new_fd, add = _inotify()
            watches = {}
            visited = set()
            watched_rules = set()
            anchored = set()

            def watch(path, mode, *, directory=True):
                rule = (path, mode)
                if rule in watched_rules:
                    return
                watched_rules.add(rule)
                mask = _MASK | (_ONLYDIR if directory else 0)
                wd = add(new_fd, os.fsencode(path), mask)
                if wd < 0:
                    raise OSError(ctypes.get_errno(), "Unable to watch Lean input", str(path))
                watches.setdefault(wd, []).append((path, mode))
                if len(watches) > _MAX_WATCHES:
                    raise OSError("Too many Lean input watches")

            def anchor(path):
                # Watching an inode alone misses replacement of an ancestor:
                # its old directory can be moved away with the inode intact.
                # Follow each symlink hop as well as its final resolved path.
                if path in anchored or path == path.parent:
                    return
                anchored.add(path)
                watch(path.parent, ("anchor", path.name))
                if path.is_symlink():
                    target = Path(os.readlink(path))
                    if not target.is_absolute():
                        target = path.parent / target
                    resolved = path.resolve(strict=True)
                    anchor(target)
                    anchor(resolved)
                anchor(path.parent)

            def walk(path, mode):
                metadata = path.stat()
                identity = (metadata.st_dev, metadata.st_ino, mode)
                if identity in visited:
                    return
                visited.add(identity)
                if path.is_symlink():
                    anchor(path)
                watch(path, mode)
                with os.scandir(path) as entries:
                    for entry in entries:
                        child_mode = _child_mode(mode, entry.name)
                        if child_mode and entry.is_dir():
                            walk(Path(entry.path), child_mode)
                        elif _relevant(mode, entry.name):
                            # Watch every input inode as well as its directory.
                            # A hardlink can be added outside this tree after setup;
                            # modifying that alias does not notify our directory.
                            # File watches also follow symlink targets, while parent
                            # watches detect atomic replacements of either path.
                            child = Path(entry.path)
                            if entry.is_symlink():
                                anchor(child)
                            watch(child, "file", directory=False)

            # Root and symlink path identities include their ancestors.
            for root in (self.project, self.toolchain):
                anchor(root)
            walk(self.project, "project")
            walk(self.toolchain, "toolchain")
        except (OSError, AttributeError, ValueError, RuntimeError):
            if new_fd is not None:
                os.close(new_fd)
            self._disable()
            return
        old_fd = self._fd
        self._fd, self._watches = new_fd, watches
        if old_fd is not None:
            os.close(old_fd)

    def _changed(self):
        changed = False
        size = 0
        while True:
            try:
                raw = os.read(self._fd, 65536)
            except BlockingIOError:
                return changed
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise
            if not raw:
                raise OSError("Lean input watcher closed unexpectedly")
            size += len(raw)
            if size > _MAX_EVENT_BYTES:
                raise OSError("Lean input event stream did not settle")
            offset = 0
            while offset < len(raw):
                if offset + _EVENT.size > len(raw):
                    raise OSError("Incomplete Lean input event")
                wd, mask, _, length = _EVENT.unpack_from(raw, offset)
                end = offset + _EVENT.size + length
                if end > len(raw):
                    raise OSError("Incomplete Lean input event name")
                name = os.fsdecode(raw[offset + _EVENT.size:end].split(b"\0", 1)[0])
                offset = end
                if mask & (_Q_OVERFLOW | _UNMOUNT | _IGNORED):
                    changed = True
                    continue
                aliases = self._watches.get(wd)
                if aliases is None:
                    raise OSError("Unknown Lean input watch")
                for _, mode in aliases:
                    relevant = (not name or name == mode[1]) if isinstance(mode, tuple) else _relevant(mode, name)
                    if relevant:
                        changed = True

    def token(self):
        with self._lock:
            if self._closed or self._disabled:
                self._generation += 1
            else:
                try:
                    # Rescan only following a mutation. Re-drain after the scan:
                    # directories created during it may need their own watches.
                    for _ in range(4):
                        if not self._changed():
                            break
                        self._generation += 1
                        self._refresh()
                        if self._disabled:
                            break
                    else:
                        self._disable()
                except OSError:
                    self._generation += 1
                    self._disable()
            return f"{self._namespace}:{self._generation}"

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._generation += 1
                self._disable()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
