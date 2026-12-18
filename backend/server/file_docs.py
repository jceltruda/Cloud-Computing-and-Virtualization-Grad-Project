"""A Store's local backends: docs as JSON files in its data folder, and files kept only there."""
import json
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from server.json_file import atomic_write_text
from server.store_docs import MISSING

log = logging.getLogger(__name__)


class FileDocs:
    """Docs in `<data_dir>/<name>.json`, kept in memory once read. One process per folder."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.cache: dict[str, Any] = {}

    @contextmanager
    def session(self) -> Iterator["FileDocs"]:
        """Return itself: the store's lock is all a tx needs."""
        yield self

    def load(self, name: str) -> Any:
        """Return a doc as saved, or MISSING; an unreadable file is moved aside."""
        path = self.data_dir / f"{name}.json"
        if not path.exists():
            return MISSING
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            aside = path.with_name(f"{path.stem}.corrupt-{int(time.time())}.json")
            log.warning("%s is unreadable; moved it to %s and started from defaults",
                        path.name, aside.name)
            try:
                os.replace(path, aside)
            except OSError:
                pass
            return MISSING

    def save(self, name: str, text: str) -> None:
        """Write one doc."""
        atomic_write_text(self.data_dir / f"{name}.json", text)

    def wipe(self) -> None:
        """Forget every doc (the store already deleted the files)."""
        self.cache.clear()


class LocalFiles:
    """No durable copies: the data folder itself is the storage."""

    def publish(self, path: Path, key: str) -> bool:  # pylint: disable=unused-argument
        """Return True if the file exists."""
        return path.is_file()

    def fetch(self, key: str, path: Path) -> bool:  # pylint: disable=unused-argument
        """Return True if the file exists."""
        return path.is_file()

    def delete(self, key: str) -> None:
        """Nothing to do: the store deleted the local file."""

    def delete_prefix(self, prefix: str) -> None:
        """Nothing to do: the store deletes local files itself."""
