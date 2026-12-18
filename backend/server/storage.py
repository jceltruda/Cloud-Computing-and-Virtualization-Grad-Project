"""Where users' data lives: one folder per user, or Postgres and S3 (see server.cloud)."""
import shutil
from pathlib import Path

import boto3

from server.cloud.database import PgDocs, Users, connect, migrate
from server.cloud.files import S3Files
from server.config import Config
from server.store import Store

USERS_DIR = "users"


class FileStorage:
    """Each user's docs and files in `<data_dir>/users/<user id>/`, for one process."""

    def __init__(self, data_dir: Path):
        self.users_dir = Path(data_dir) / USERS_DIR
        self._deleted: set[str] = set()

    def ids(self) -> list[str]:
        """Return the id of every user with a folder."""
        return sorted(folder.name for folder in self.users_dir.glob("*") if folder.is_dir())

    def exists(self, user_id: str) -> bool:
        """Return True if the user has a folder."""
        return (self.users_dir / user_id).exists()

    def store(self, user_id: str) -> Store:
        """Return the user's Store."""
        return Store(self.users_dir / user_id)

    def forget(self, user_id: str, store: Store) -> None:
        """Delete the user's folder and refuse them from now on."""
        self._deleted.add(user_id)
        shutil.rmtree(store.data_dir, ignore_errors=True)

    def is_deleted(self, user_id: str) -> bool:
        """Return True if the user deleted their account while this process ran."""
        return user_id in self._deleted


class CloudStorage:
    """Each user's docs in Postgres and files in S3; `<data_dir>/users/` is only a cache."""

    def __init__(self, config: Config):
        self.pool = connect(config.cloud.database_url, config.cloud.db_pool_size)
        migrate(self.pool)
        self.users = Users(self.pool)
        self.cache_dir = Path(config.data_dir) / USERS_DIR
        self.bucket = config.cloud.s3_bucket
        self._s3 = None
        if self.bucket:
            self._s3 = boto3.client("s3", region_name=config.cloud.region or None)

    def ids(self) -> list[str]:
        """Return the id of every user."""
        return self.users.ids()

    def exists(self, user_id: str) -> bool:
        """Return True if the user has saved anything."""
        return self.users.exists(user_id)

    def store(self, user_id: str) -> Store:
        """Return the user's Store."""
        files = S3Files(self._s3, self.bucket, user_id) if self._s3 else None
        return Store(self.cache_dir / user_id, docs=PgDocs(self.pool, user_id), files=files)

    def forget(self, user_id: str, store: Store) -> None:
        """Delete the user's docs, files and cache, and refuse them from now on."""
        store.wipe()
        self.users.mark_deleted(user_id)
        shutil.rmtree(store.data_dir, ignore_errors=True)

    def is_deleted(self, user_id: str) -> bool:
        """Return True if the user deleted their account."""
        return self.users.is_deleted(user_id)


def make_storage(config: Config) -> FileStorage | CloudStorage:
    """Return CloudStorage when DATABASE_URL is set, else FileStorage."""
    if config.cloud.database_url:
        return CloudStorage(config)
    return FileStorage(config.data_dir)
