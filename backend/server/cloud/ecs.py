"""What a worker learns from ECS: its id and address, and how to protect itself from scale-in."""
import json
import logging
import secrets
import socket
import time

import httpx

from server.cloud.settings import CloudConfig

log = logging.getLogger(__name__)

METADATA_WAIT_S = 60
PROTECTION_MINUTES = 120


def _metadata(path: str) -> dict:
    """Return the ECS container metadata file once it is ready, or {} outside ECS."""
    if not path:
        return {}
    deadline = time.monotonic() + METADATA_WAIT_S
    while True:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            if data.get("MetadataFileStatus") == "READY":
                return data
        except (OSError, ValueError):
            pass
        if time.monotonic() > deadline:
            log.warning("The ECS metadata file never became ready")
            return {}
        time.sleep(1)


def identity(cloud: CloudConfig) -> tuple[str, str]:
    """Return (worker id, the address the API reaches this worker at)."""
    data = _metadata(cloud.ecs_metadata_file)
    task = (data.get("TaskARN") or "").rsplit("/", 1)[-1]
    worker_id = task or f"{socket.gethostname()}-{secrets.token_hex(3)}"
    if cloud.worker_url:
        return worker_id, cloud.worker_url
    # On ECS, the API reaches the worker at its host's private IP and the port Docker mapped
    host_port = next((mapping.get("HostPort") for mapping in data.get("PortMappings") or []
                      if mapping.get("ContainerPort") == cloud.worker_port), None)
    host_ip = data.get("HostPrivateIPv4Address")
    if host_ip and host_port:
        return worker_id, f"http://{host_ip}:{host_port}"
    return worker_id, f"http://{socket.gethostname()}:{cloud.worker_port}"


class TaskProtection:  # pylint: disable=too-few-public-methods  # one call: set
    """ECS task scale-in protection: a busy worker is never stopped by scaling in."""

    def __init__(self, agent_uri: str):
        self.url = agent_uri
        self.enabled = False

    def set(self, enabled: bool) -> None:
        """Turn protection on (renewing it) or off; a no-op outside ECS."""
        if not self.url or (not enabled and not self.enabled):
            return
        body = {"ProtectionEnabled": enabled}
        if enabled:
            body["ExpiresInMinutes"] = PROTECTION_MINUTES
        try:
            response = httpx.put(f"{self.url}/task-protection/v1/state", json=body, timeout=5)
            response.raise_for_status()
            self.enabled = enabled
        except httpx.HTTPError:
            log.warning("Couldn't set task protection to %s", enabled, exc_info=True)
