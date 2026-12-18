"""The API's control loop: recovers dead workers' jobs, re-sends lost runs, scales the workers."""
import logging
import threading
import time
from dataclasses import dataclass

import boto3
import psycopg

from server import jobs
from server.cloud.dispatch import FILL, SUBMIT
from server.cloud.fleet import BUSY_STATES, IDLE
from server.cloud.services import CloudServices
from server.jobs import JobState

log = logging.getLogger(__name__)

LEADER_LOCK = 6963  # Postgres advisory lock: only one API process runs the controller
NEVER_STARTED = "No worker could start the submit. It's still ready for you to try again."


@dataclass
class Demand:
    """What the scaler saw on one tick."""

    queued: int  # runs waiting for a worker
    in_flight: int  # messages a worker took and is running
    busy: int  # workers running a job or holding a window
    idle: int
    desired: int  # workers wanted

    def metrics(self) -> dict[str, int]:
        """Return the CloudWatch metrics for this tick."""
        return {"QueuedJobs": self.queued, "InFlightJobs": self.in_flight,
                "BusyWorkers": self.busy, "IdleWorkers": self.idle,
                "DesiredWorkers": self.desired}


def wanted_workers(queued: int, busy: int, spare: int, low: int, high: int) -> int:
    """Return how many workers to run: one per busy worker and per waiting job, plus spares."""
    return max(low, min(high, busy + queued + spare))


class Controller:  # pylint: disable=too-many-instance-attributes  # clients and scaling state
    """Keeps the fleet healthy and sized to the queue."""

    def __init__(self, services: CloudServices):
        self.services = services
        self.cloud = services.config.cloud
        self.stopping = threading.Event()
        self._leader: psycopg.Connection | None = None
        self._low_since: float | None = None
        self._thread: threading.Thread | None = None
        region = self.cloud.region or None
        self.ecs = boto3.client("ecs", region_name=region) if self.cloud.ecs_cluster else None
        self.metrics = (boto3.client("cloudwatch", region_name=region)
                        if self.cloud.metrics_namespace else None)

    def start(self) -> None:
        """Run the loop on a background thread."""
        self._thread = threading.Thread(target=self._loop, name="controller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the loop and give up leadership."""
        self.stopping.set()
        if self._thread is not None:
            self._thread.join(10)
        if self._leader is not None:
            self._leader.close()

    def _loop(self) -> None:
        """Tick until stopped, while this process is the leader."""
        while not self.stopping.wait(self.cloud.control_interval_s):
            try:
                if self._is_leader():
                    self.tick()
            except Exception:  # pylint: disable=broad-except  # the next tick tries again
                log.exception("Controller tick failed")

    def tick(self) -> Demand:
        """Recover, re-send, then scale; return what the scaler saw."""
        self.reap_dead_workers()
        self.resend_stale_runs()
        return self.scale()

    def _is_leader(self) -> bool:
        """Return True while this process holds the leader lock (taking it if it is free)."""
        if self._leader is not None and not self._leader.closed:
            try:
                self._leader.execute("SELECT 1")
                return True
            except psycopg.Error:
                self._leader.close()
        self._leader = None
        conn = psycopg.connect(self.cloud.database_url, autocommit=True)
        if conn.execute("SELECT pg_try_advisory_lock(%s)", (LEADER_LOCK,)).fetchone()[0]:
            self._leader = conn
            log.info("This API process now runs the controller")
            return True
        conn.close()
        return False

    def reap_dead_workers(self) -> None:
        """Recover the job of each worker that stopped sending heartbeats, then forget it."""
        for worker in self.services.fleet.dead():
            if worker.user_id and worker.job_id:
                self._recover_job(worker.id, worker.user_id, worker.job_id)
            self.services.fleet.remove(worker.id)
            log.warning("Worker %s stopped responding; recovered its job", worker.id)

    def _recover_job(self, worker_id: str, user_id: str, job_id: str) -> None:
        """Put a dead worker's job back in line, or hand it off if it may have been sent."""
        store = self.services.store_for(user_id)
        if store is None:
            return
        with store.tx() as db:
            job = jobs.find(db, job_id)
            if job is None or job["internal"].get("workerId") != worker_id:
                return
            requeued = jobs.recover_orphan(db, job, store.now())
        if requeued:
            self.services.dispatcher.dispatch_queued(user_id, store)

    def resend_stale_runs(self) -> None:
        """Deal with runs no worker started in two visibility timeouts (lost or dead-lettered)."""
        # While messages still wait in the queue, every worker is busy: nothing is lost yet
        if int(self._queue_attributes()["ApproximateNumberOfMessages"]):
            return
        for run in self.services.runs.stale(2 * self.cloud.visibility_timeout_s):
            self.services.runs.finished(run.id, "lost")
            log.warning("Run %s (job %s) was never started; sending it again", run.id, run.job_id)
            store = self.services.store_for(run.user_id)
            if store is None:
                continue
            with store.tx() as db:
                job = jobs.find(db, run.job_id)
                if job is None:
                    continue
                internal = job["internal"]
                if run.kind == FILL and internal.get("dispatchId") == run.id:
                    internal["dispatchId"] = None  # sent again below
                elif run.kind == SUBMIT and internal.get("runId") == run.id \
                        and job.get("state") == JobState.RUNNING and not internal.get("workerId"):
                    job.update(state=JobState.READY, phase=None)
                    internal.update(runId=None, submitOutcome={
                        "runId": run.id, "status": 502, "code": "submit_failed",
                        "message": NEVER_STARTED})
            self.services.dispatcher.dispatch_queued(run.user_id, store)

    def scale(self) -> Demand:
        """Set the worker service's desired count from the waiting runs and the fleet."""
        attributes = self._queue_attributes()
        queued = self.services.runs.waiting()  # exact, where SQS's counts lag behind
        counts = self.services.fleet.counts()
        busy = sum(counts.get(state, 0) for state in BUSY_STATES)
        demand = Demand(queued, int(attributes.get("ApproximateNumberOfMessagesNotVisible", 0)),
                        busy, counts.get(IDLE, 0), wanted_workers(
                            queued, busy, self.cloud.worker_spare_tasks,
                            self.cloud.worker_min_tasks, self.cloud.worker_max_tasks))
        if self.ecs is not None:
            self._set_desired(demand.desired)
        self._publish(demand)
        return demand

    def _queue_attributes(self) -> dict[str, str]:
        """Return SQS's (approximate) counts of waiting and in-flight messages."""
        return self.services.sqs.get_queue_attributes(
            QueueUrl=self.cloud.sqs_queue_url, AttributeNames=[
                "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])[
                    "Attributes"]

    def _set_desired(self, desired: int) -> None:
        """Scale out at once; scale in only after demand stayed lower for the cooldown."""
        service = self.ecs.describe_services(cluster=self.cloud.ecs_cluster,
                                             services=[self.cloud.worker_service])["services"][0]
        current = service["desiredCount"]
        self._put("RunningWorkerTasks", service["runningCount"])
        if desired < current:
            if self._low_since is None:
                self._low_since = time.monotonic()
            if time.monotonic() - self._low_since < self.cloud.scale_in_cooldown_s:
                return
        self._low_since = None
        if desired == current:
            return
        self.ecs.update_service(cluster=self.cloud.ecs_cluster,
                                service=self.cloud.worker_service, desiredCount=desired)
        log.info("Worker tasks: %d -> %d", current, desired)

    def _publish(self, demand: Demand) -> None:
        """Send the tick's metrics to CloudWatch."""
        for name, value in demand.metrics().items():
            self._put(name, value)

    def _put(self, name: str, value: int) -> None:
        """Send one metric to CloudWatch (when configured)."""
        if self.metrics is None:
            return
        try:
            self.metrics.put_metric_data(Namespace=self.cloud.metrics_namespace, MetricData=[
                {"MetricName": name, "Value": value, "Unit": "Count"}])
        except Exception:  # pylint: disable=broad-except  # metrics never stop scaling
            log.warning("Couldn't publish metric %s", name, exc_info=True)
