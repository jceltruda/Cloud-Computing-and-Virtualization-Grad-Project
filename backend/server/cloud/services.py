"""The shared clients a distributed process uses, built once from the config."""
from dataclasses import dataclass

import boto3

from server.cloud.dispatch import Dispatcher
from server.cloud.fleet import Fleet, RunLog
from server.config import Config
from server.storage import CloudStorage
from server.store import Store


@dataclass
class CloudServices:
    """Storage, the fleet and run log, the queue and its dispatcher."""

    config: Config
    storage: CloudStorage
    fleet: Fleet
    runs: RunLog
    dispatcher: Dispatcher
    sqs: object

    @property
    def token(self) -> str:
        """Return the secret the API and workers share."""
        return self.config.cloud.worker_token

    def store_for(self, user_id: str) -> Store | None:
        """Return the user's Store, or None if they deleted their account or never saved."""
        if self.storage.is_deleted(user_id) or not self.storage.exists(user_id):
            return None
        return self.storage.store(user_id)


def build_services(config: Config, storage: CloudStorage) -> CloudServices:
    """Return the services over `storage`'s database and the configured queue."""
    cloud = config.cloud
    sqs = boto3.client("sqs", region_name=cloud.region or None)
    runs = RunLog(storage.pool)
    return CloudServices(config, storage, Fleet(storage.pool, cloud.dead_after_s), runs,
                         Dispatcher(sqs, cloud.sqs_queue_url, runs), sqs)
