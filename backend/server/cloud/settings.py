"""Settings for running distributed on AWS, read once from the environment."""
import os
from dataclasses import dataclass

# all: the API runs its own workers (one machine). api: runs go to SQS. worker: takes them.
ROLES = ("all", "api", "worker")


def env_str(name: str, default: str = "") -> str:
    """Return an environment variable, treating unset, blank and "none" as `default`."""
    value = (os.getenv(name) or "").strip()
    return default if value.lower() in ("", "none") else value


def env_int(name: str, default: int) -> int:
    """Return a whole-number environment variable, or `default`."""
    value = env_str(name)
    return int(value) if value else default


@dataclass
class CloudConfig:  # pylint: disable=too-many-instance-attributes  # one field per setting
    """How this process takes part in the distributed system."""

    role: str = "all"
    database_url: str = ""
    db_pool_size: int = 10
    s3_bucket: str = ""
    sqs_queue_url: str = ""
    region: str = ""
    worker_token: str = ""  # API -> worker calls carry it; workers refuse any other caller
    worker_port: int = 8081
    worker_url: str = ""  # how the API reaches this worker; found from ECS when empty
    hold_timeout_s: int = 1800  # how long a worker keeps a filled window open for review
    visibility_timeout_s: int = 180
    max_run_attempts: int = 3
    heartbeat_s: int = 10
    dead_after_s: int = 45  # a worker silent this long is gone
    ecs_cluster: str = ""
    worker_service: str = ""
    worker_min_tasks: int = 0
    worker_max_tasks: int = 12
    worker_spare_tasks: int = 0
    scale_in_cooldown_s: int = 180
    control_interval_s: int = 15
    metrics_namespace: str = ""
    ecs_metadata_file: str = ""  # set by ECS inside a task; empty elsewhere
    ecs_agent_uri: str = ""  # set by ECS inside a task; empty elsewhere

    @property
    def queued(self) -> bool:
        """Return True when runs go through SQS to separate worker processes."""
        return self.role != "all"


def load_cloud_config() -> CloudConfig:
    """Return a CloudConfig from the current environment."""
    role = env_str("AUTOAPPLY_ROLE", "all").lower()
    if role not in ROLES:
        raise ValueError(f"AUTOAPPLY_ROLE must be one of {', '.join(ROLES)}, got {role!r}")
    config = CloudConfig(
        role=role,
        database_url=env_str("DATABASE_URL"),
        db_pool_size=env_int("DB_POOL_SIZE", 10 if role != "worker" else 4),
        s3_bucket=env_str("S3_BUCKET"),
        sqs_queue_url=env_str("SQS_QUEUE_URL"),
        region=env_str("AWS_REGION", env_str("AWS_DEFAULT_REGION")),
        worker_token=env_str("WORKER_TOKEN"),
        worker_port=env_int("WORKER_PORT", 8081),
        worker_url=env_str("WORKER_URL"),
        hold_timeout_s=env_int("HOLD_TIMEOUT_S", 1800),
        visibility_timeout_s=env_int("SQS_VISIBILITY_TIMEOUT_S", 180),
        max_run_attempts=env_int("MAX_RUN_ATTEMPTS", 3),
        heartbeat_s=env_int("WORKER_HEARTBEAT_S", 10),
        dead_after_s=env_int("WORKER_DEAD_AFTER_S", 45),
        ecs_cluster=env_str("ECS_CLUSTER"),
        worker_service=env_str("WORKER_SERVICE"),
        worker_min_tasks=env_int("WORKER_MIN_TASKS", 0),
        worker_max_tasks=env_int("WORKER_MAX_TASKS", 12),
        worker_spare_tasks=env_int("WORKER_SPARE_TASKS", 0),
        scale_in_cooldown_s=env_int("SCALE_IN_COOLDOWN_S", 180),
        control_interval_s=env_int("CONTROL_INTERVAL_S", 15),
        metrics_namespace=env_str("METRICS_NAMESPACE"),
        ecs_metadata_file=env_str("ECS_CONTAINER_METADATA_FILE"),
        ecs_agent_uri=env_str("ECS_AGENT_URI"),
    )
    if config.queued and not (config.database_url and config.sqs_queue_url):
        raise ValueError(f"AUTOAPPLY_ROLE={role} needs DATABASE_URL and SQS_QUEUE_URL")
    if config.queued and not config.worker_token:
        raise ValueError(f"AUTOAPPLY_ROLE={role} needs WORKER_TOKEN")
    return config
