"""JSON-document storage for one user's data folder, guarded by one lock."""
import copy
import json
import logging
import secrets
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from fastapi import Request

from server.file_docs import FileDocs, LocalFiles
from server.json_file import dump_json
from server.store_docs import DOC_DEFAULTS, upgrade_doc

__all__ = ["Db", "Store", "get_store", "iso", "new_id", "parse_iso", "utc_now"]

log = logging.getLogger(__name__)

GITIGNORE = ".gitignore"


def new_id(prefix: str) -> str:
    """Return a new random id, `<prefix>-<8 hex>`: new_id("a") -> "a-1f2e3d4c"."""
    return f"{prefix}-{secrets.token_hex(4)}"


def utc_now() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    """Return the moment as ISO 8601 in UTC with whole seconds: 2026-10-20T13:41:00Z."""
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(text: str | None) -> datetime | None:
    """Return the moment an ISO 8601 string names (UTC if it has no zone), or None."""
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class Db:
    """The view a `store.tx()` block works on: `db.<doc name>` is the live in-memory doc.

    Reading a doc snapshots it; on exit only docs whose JSON changed are saved. Assigning
    `db.jobs = [...]` replaces a doc.
    """

    def __init__(self, docs: dict, load: Callable[[str], Any]):
        object.__setattr__(self, "_docs", docs)
        object.__setattr__(self, "_load", load)
        object.__setattr__(self, "_snapshots", {})

    def _touch(self, name: str) -> None:
        """Load a doc on first use and snapshot it the first time this block uses it."""
        if name not in DOC_DEFAULTS:
            raise AttributeError(f"Unknown store doc {name!r}")
        if name not in self._docs:
            self._docs[name] = self._load(name)
        if name not in self._snapshots:
            self._snapshots[name] = dump_json(self._docs[name])

    def __getattr__(self, name: str) -> Any:
        """Return the live doc called `name`."""
        if name.startswith("_"):
            raise AttributeError(name)
        self._touch(name)
        return self._docs[name]

    def __setattr__(self, name: str, value: Any) -> None:
        """Replace the doc called `name`."""
        self._touch(name)
        self._docs[name] = value

    def _changed(self) -> list[tuple[str, str]]:
        """Return (name, new JSON) for each touched doc that changed; raise if one isn't JSON."""
        out = []
        for name, before in self._snapshots.items():
            after = dump_json(self._docs[name])
            if after != before:
                out.append((name, after))
        return out

    def _rollback(self) -> None:
        """Put every touched doc back the way it was before the block."""
        for name, before in self._snapshots.items():
            self._docs[name] = json.loads(before)


class Store:
    """All JSON docs of one user, guarded by one lock, plus the user's files.

    `docs` keeps the docs: FileDocs (`<data_dir>/<name>.json`, one process per folder) or
    PgDocs (Postgres, any number of processes). Changed docs are saved when a `tx()` block
    exits cleanly. `files` keeps durable copies of files: `data_dir` is then only a local cache.
    """

    def __init__(self, data_dir: Path | str, clock: Callable[[], datetime] = utc_now,
                 docs=None, files=None):
        self.data_dir = Path(data_dir)
        self.lock = threading.RLock()
        self.clock = clock
        self.docs = docs if docs is not None else FileDocs(self.data_dir)
        self.files = files if files is not None else LocalFiles()
        self._tx_db: Db | None = None
        self._tx_depth = 0
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_gitignore()

    # ----- clock -----

    def now(self) -> datetime:
        """Return the current time (UTC, timezone-aware); tests can pass a fake `clock`."""
        return self.clock()

    def now_iso(self) -> str:
        """Return the current time as an ISO 8601 string."""
        return iso(self.now())

    # ----- paths and files -----

    def path(self, *parts: str) -> Path:
        """Return a path inside the data folder (not created)."""
        return self.data_dir.joinpath(*parts)

    def dir(self, *parts: str) -> Path:
        """Return a folder inside the data folder, created if needed: store.dir("screenshots")."""
        target = self.path(*parts)
        target.mkdir(parents=True, exist_ok=True)
        return target

    def save_file(self, *parts: str) -> bool:
        """Keep a durable copy of a local file; return True if the file exists anywhere."""
        return self.files.publish(self.path(*parts), "/".join(parts))

    def local_file(self, *parts: str) -> Path | None:
        """Return the local path of a file, fetched from durable storage if needed, or None."""
        path = self.path(*parts)
        return path if self.files.fetch("/".join(parts), path) else None

    def delete_file(self, *parts: str) -> None:
        """Delete a file here and in durable storage."""
        self.path(*parts).unlink(missing_ok=True)
        self.files.delete("/".join(parts))

    def delete_files(self, folder: str) -> None:
        """Delete every durable file under `folder/`."""
        self.files.delete_prefix(folder + "/")

    # ----- transactions -----

    @contextmanager
    def tx(self) -> Iterator[Db]:
        """Hold the lock for `with store.tx() as db:` and save changed docs on a clean exit.

        Nested tx() calls in the same thread join the outer one; it saves at the outermost exit.
        """
        with self.lock:
            if self._tx_db is not None:
                self._tx_depth += 1
                try:
                    yield self._tx_db
                finally:
                    self._tx_depth -= 1
                return
            with self.docs.session() as session:
                db = Db(session.cache, lambda name: upgrade_doc(name, session.load(name)))
                self._tx_db, self._tx_depth = db, 1
                try:
                    yield db
                    for name, text in db._changed():  # pylint: disable=protected-access
                        session.save(name, text)
                except BaseException:
                    db._rollback()  # pylint: disable=protected-access
                    raise
                finally:
                    self._tx_db, self._tx_depth = None, 0

    def read(self, name: str) -> Any:
        """Return a deep copy of one doc, safe to use outside the lock."""
        with self.tx() as db:
            return copy.deepcopy(getattr(db, name))

    # ----- reset (DELETE /account) -----

    def wipe(self) -> None:
        """Delete every doc and file of the user (keeping .gitignore) and reset every doc."""
        with self.lock:
            for entry in self.data_dir.iterdir():
                if entry.name == GITIGNORE:
                    continue
                try:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
                except OSError:
                    log.warning("Couldn't delete %s from the data dir", entry.name, exc_info=True)
            self.docs.wipe()
            self.files.delete_prefix("")
            self._ensure_gitignore()

    # ----- data folder -----

    def _ensure_gitignore(self) -> None:
        """Keep the data folder out of git."""
        marker = self.path(GITIGNORE)
        if not marker.exists():
            marker.write_text("# Created by the AutoApply server: keep local data out of git.\n*\n",
                              encoding="utf-8")


def get_store(request: Request) -> Store:
    """Return the signed-in user's Store (a FastAPI dependency)."""
    return request.app.state.accounts.of(request).store
