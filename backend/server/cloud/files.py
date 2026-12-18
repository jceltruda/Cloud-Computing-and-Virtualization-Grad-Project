"""Durable copies of users' files (resumes, screenshots) in S3, under `users/<user id>/`."""
from pathlib import Path

from botocore.exceptions import ClientError


class S3Files:
    """One user's files in an S3 bucket; the store's data folder is a local cache of them."""

    def __init__(self, client, bucket: str, user_id: str):
        self.client = client
        self.bucket = bucket
        self.prefix = f"users/{user_id}/"

    def publish(self, path: Path, key: str) -> bool:
        """Upload a local file; without one, return True if S3 already has it."""
        if path.is_file():
            self.client.upload_file(str(path), self.bucket, self.prefix + key)
            return True
        return self._exists(key)

    def fetch(self, key: str, path: Path) -> bool:
        """Download a file unless it is already here; return True if it is here now."""
        if path.is_file():
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.client.download_file(self.bucket, self.prefix + key, str(path))
        except ClientError as error:
            if _missing(error):
                return False
            raise
        return True

    def delete(self, key: str) -> None:
        """Delete one file."""
        self.client.delete_object(Bucket=self.bucket, Key=self.prefix + key)

    def delete_prefix(self, prefix: str) -> None:
        """Delete every file whose key starts with `prefix` ("" for all of them)."""
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self.prefix + prefix)
        for page in pages:
            keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
            if keys:
                self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys})

    def _exists(self, key: str) -> bool:
        """Return True if S3 has the file."""
        try:
            self.client.head_object(Bucket=self.bucket, Key=self.prefix + key)
        except ClientError as error:
            if _missing(error):
                return False
            raise
        return True


def _missing(error: ClientError) -> bool:
    """Return True for S3's not-found errors."""
    return error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound")
