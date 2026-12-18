"""The SQS run queue: sending runs to it, and keeping a taken message hidden while it runs."""
import json
import logging
import threading

from server import jobs
from server.cloud.fleet import RunLog
from server.job_queue import JobQueue
from server.jobs import JobState
from server.store import Store, new_id

log = logging.getLogger(__name__)

FILL, SUBMIT = "fill", "submit"
MAX_DISPATCHES = 5  # a job re-sent this often (lost messages, DLQ) gives up


class Dispatcher:
    """Puts one message per run on the queue and logs the run."""

    def __init__(self, sqs, queue_url: str, runs: RunLog):
        self.sqs = sqs
        self.queue_url = queue_url
        self.runs = runs

    def send(self, user_id: str, job_id: str, kind: str, run_id: str) -> None:
        """Queue one run."""
        self.runs.queued(run_id, user_id, job_id, kind)
        self.sqs.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps(
            {"user": user_id, "job": job_id, "kind": kind, "run": run_id}))

    def dispatch_queued(self, user_id: str, store: Store) -> list[str]:
        """Release waiting jobs, then queue a fill for each queued job not sent yet.

        Nothing is sent while the user is paused. Returns the ids of the jobs sent.
        """
        sent = []
        with store.tx() as db:
            queue = JobQueue(db, store.now())
            queue.promote_waiting()
            if db.state.get("paused"):
                return []
            for job_id in queue.order():
                job = jobs.find(db, job_id)
                if job is None or job.get("state") != JobState.QUEUED:
                    continue
                # A worker fills the job only while this id still matches, so a stale or
                # duplicate message does nothing
                internal = job["internal"]
                if internal.get("dispatchId"):
                    continue
                internal["dispatches"] = int(internal.get("dispatches") or 0) + 1
                if internal["dispatches"] > MAX_DISPATCHES:
                    internal["dispatches"] = 0
                    _give_up(db, store, job)
                    continue
                internal["dispatchId"] = new_id("run")
                sent.append((job_id, internal["dispatchId"]))
        for job_id, run_id in sent:
            try:
                self.send(user_id, job_id, FILL, run_id)
            except Exception:  # pylint: disable=broad-except  # the next wake sends it again
                log.exception("Couldn't queue job %s", job_id)
                with store.tx() as db:
                    job = jobs.find(db, job_id)
                    if job is not None and job["internal"].get("dispatchId") == run_id:
                        job["internal"]["dispatchId"] = None
        return [job_id for job_id, _run in sent]


def _give_up(db, store: Store, job: dict) -> None:
    """Send a job that never got started back to `open`, saying why."""
    jobs.reset_progress(job)
    jobs.remove_from_queue(db, job["id"])
    reason = "Last try didn't finish: No worker could start it; try again"
    job.update(state=JobState.OPEN, reason=reason)
    jobs.add_event(job, jobs.EventKind.RED, reason, store.now_iso())


class VisibilityKeeper:  # pylint: disable=too-few-public-methods  # one call: stop
    """Keeps a taken message invisible to other workers while its run goes on."""

    def __init__(self, sqs, queue_url: str, receipt: str, timeout_s: int):
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._renew, name="visibility", daemon=True,
                                        args=(sqs, queue_url, receipt, timeout_s))
        self._thread.start()

    def _renew(self, sqs, queue_url: str, receipt: str, timeout_s: int) -> None:
        """Extend the message's visibility every third of its timeout."""
        while not self._stop.wait(max(1, timeout_s // 3)):
            try:
                sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=receipt,
                                              VisibilityTimeout=timeout_s)
            except Exception:  # pylint: disable=broad-except  # worst case: a duplicate is skipped
                log.warning("Couldn't extend a message's visibility", exc_info=True)

    def stop(self) -> None:
        """Stop renewing."""
        self._stop.set()
        self._thread.join(5)
