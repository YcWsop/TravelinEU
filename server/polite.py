"""Shared manners for the free services behind these tools: spacing, cooling off, a disk cache.

Several clients (Claude sessions, Codex) run their own copy of the server, so the cache, the
request slots and the "we were told to slow down" mark live on disk, where all of them see it.
"""
import gzip
import hashlib
import json
import os
import tempfile
import threading
import time
import zlib
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen

try:
    import msvcrt
except ImportError:
    import fcntl

# Repo-local: Claude and Codex are packaged apps with private AppData views, so a folder beside
# the code is the one place both of them see.
CACHE = Path(os.environ.get("TRAVEL_MCP_CACHE") or Path(__file__).resolve().parents[1] / "cache")
_pruned = set()


class Busy(RuntimeError):
    """The service refused us recently; nothing was sent."""


def read(request, timeout):
    """Body of the reply, asked compressed: these JSON and CSV replies shrink 3 to 12 times."""
    request.add_header("Accept-Encoding", "gzip")
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read()
        return gzip.decompress(body) if response.headers.get("Content-Encoding") == "gzip" else body
    except (HTTPException, EOFError, zlib.error) as exc:
        raise OSError(f"Reply cut short: {exc!r}") from exc


def _lock(handle, take=True):
    """Take the file or raise OSError. If its owner dies, the system lets go of it."""
    if os.name == "nt":
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK if take else msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB if take else fcntl.LOCK_UN)


class Gate:
    """`with gate:` around each request: at most `parallel` at once on this computer, all clients
    together, and `spacing` seconds apart within this one."""

    def __init__(self, name, spacing, parallel, cooldown):
        self.name, self.spacing, self.cooldown, self.parallel = name, spacing, cooldown, parallel
        self._slots = threading.BoundedSemaphore(parallel)
        self._held = threading.local()
        self._lock = threading.Lock()
        self._next = 0.0

    @property
    def _mark(self):
        return CACHE / f"cooldown-{self.name}.json"

    def _check(self):
        try:
            left = json.loads(self._mark.read_text(encoding="utf-8"))["until"] - time.time()
        except (OSError, ValueError, KeyError, TypeError):
            return
        if 0 < left <= 3600:
            raise Busy(f"{self.name} refused recent requests; nothing sent. Try again in "
                       f"{int(left) + 1} s or use another source")

    def refused(self, seconds=None):
        """Stop every client from asking this service for a while."""
        _write(self._mark, {"until": time.time() + (seconds or self.cooldown)})

    def _claim(self):
        """A slot shared through the disk with the other clients' servers."""
        while True:
            for number in range(self.parallel):
                try:
                    CACHE.mkdir(parents=True, exist_ok=True)
                    handle = open(CACHE / f"slot-{self.name}-{number}", "ab")
                except OSError:     # no shared folder: this process still keeps its own limit
                    return None
                try:
                    _lock(handle)
                    return handle
                except OSError:
                    handle.close()
            time.sleep(0.05)

    def __enter__(self):
        self._slots.acquire()
        self._held.slot = None
        try:
            self._held.slot = self._claim()
            with self._lock:
                now = time.monotonic()
                start = max(now, self._next)
                self._next = start + self.spacing
            time.sleep(start - now)
            self._check()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        if self._held.slot:
            try:
                _lock(self._held.slot, take=False)
            except OSError:
                pass            # closing it lets go as well, only later
            self._held.slot.close()
        self._slots.release()


def _write(path, value):
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(value, ensure_ascii=False).encode()   # json.dump is 4 times slower
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as out:
            tmp = Path(out.name)
            out.write(gzip.compress(data, 1) if path.suffix == ".gz" else data)
        os.replace(tmp, path)
    except OSError:         # a read-only or full disk only costs us the cache
        if tmp:
            tmp.unlink(missing_ok=True)


def _prune(folder, max_age):
    if folder in _pruned:
        return
    _pruned.add(folder)
    try:
        for path in folder.glob("*.json*"):
            if time.time() - path.stat().st_mtime > max(max_age, 86400):   # may hold longer-lived ones
                path.unlink(missing_ok=True)
    except OSError:
        pass


def remember(kind, key, fresh, fetch, stale=0, keep=lambda reply: True):
    """Reply for key from disk if younger than `fresh` seconds, else fetch() it. -> (reply, age)

    When fetch() fails, a copy younger than `stale` seconds is used instead of an error.
    """
    folder = CACHE / kind
    digest = hashlib.sha1(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    path = folder / f"{digest}.json.gz"         # one reachability reply is 30 MB unpacked
    old, age = None, None
    try:
        age = max(0.0, time.time() - path.stat().st_mtime)
        if age < max(fresh, stale):
            old = json.loads(gzip.decompress(path.read_bytes()))
    except (OSError, ValueError, EOFError, zlib.error):
        old = None
    if old is not None and age < fresh:
        return old, age
    try:
        reply = fetch()
    except RuntimeError:
        if old is not None:
            return old, age
        raise
    if keep(reply):
        _write(path, reply)
        _prune(folder, max(fresh, stale))
    return reply, 0.0
