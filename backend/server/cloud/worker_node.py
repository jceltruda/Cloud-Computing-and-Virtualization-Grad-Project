"""A worker container: takes one run at a time from the queue and holds its window for review."""
import json
import logging
import threading
import time
from dataclasses import dataclass

from server import jobs
from server.answer_bank import AnswerBank
from server.applications.submitter import Submitter
from server.cloud.dispatch import FILL, SUBMIT, VisibilityKeeper
from server.cloud.ecs import TaskProtection
from server.cloud.fleet import HOLDING, IDLE, RUNNING, STOPPING
from server.cloud.services import CloudServices
from server.errors import ApiError
from server.jobs import JobState
from server.runs.agent_worker import AgentWorker
from server.store import Store

log = logging.getLogger(__name__)

RECEIVE_WAIT_S = 20
HOLD_CHECK_S = 2.0
PROTECTION_RENEW_S = 600
HELD_STATES = (JobState.READY, JobState.HANDOFF, JobState.RUNNING)
TOO_MANY_TRIES = "The agent stopped unexpectedly on this job {} times"


@dataclass
class Current:
    """The run a worker is doing, or the window it holds."""

    user_id: str
    job_id: str
    store: Store
    agent: AgentWorker


class WorkerNode:  # pylint: disable=too-many-instance-attributes  # one worker's whole state
    """Takes runs from SQS one at a time and runs them with the server's own AgentWorker."""

    def __init__(self, services: CloudServices, worker_id: str, address: str,
                 protection: TaskProtection | None = None):
        self.services = services
        self.config = services.config
        self.cloud = services.config.cloud
        self.id = worker_id
        self.address = address
        self.protection = protection or TaskProtection(self.cloud.ecs_agent_uri)
        self.stopping = threading.Event()
        self.current: Current | None = None
        self.state = IDLE
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        """Register, then start the queue loop and the heartbeat."""
        self.services.fleet.register(self.id, self.address)
        log.info("Worker %s listening at %s", self.id, self.address)
        for target, name in ((self._loop, "queue"), (self._beat, "heartbeat")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 100.0) -> None:
        """Stop taking runs; a run in progress stops at its next field and is queued again."""
        self.stopping.set()
        self._set_state(STOPPING)
        for thread in self._threads:
            thread.join(timeout)
        self.services.fleet.remove(self.id)

    def _loop(self) -> None:
        """Take messages until stopped."""
        while not self.stopping.is_set():
            try:
                reply = self.services.sqs.receive_message(
                    QueueUrl=self.cloud.sqs_queue_url, MaxNumberOfMessages=1,
                    WaitTimeSeconds=RECEIVE_WAIT_S,
                    VisibilityTimeout=self.cloud.visibility_timeout_s)
            except Exception:  # pylint: disable=broad-except  # keep polling through outages
                log.exception("Couldn't read the queue")
                self.stopping.wait(5)
                continue
            for message in reply.get("Messages", []):
                try:
                    self.handle(message)
                except Exception:  # pylint: disable=broad-except  # the message comes back
                    log.exception("Handling a message failed")
                    self.current = None

    def _beat(self) -> None:
        """Send a heartbeat now and then, and keep task protection fresh while busy."""
        renewed = time.monotonic()
        while not self.stopping.wait(self.cloud.heartbeat_s):
            try:
                self.services.fleet.heartbeat(self.id)
                if self.state in (RUNNING, HOLDING) and \
                        time.monotonic() - renewed > PROTECTION_RENEW_S:
                    self.protection.set(True)
                    renewed = time.monotonic()
            except Exception:  # pylint: disable=broad-except  # a missed beat is retried
                log.exception("Heartbeat failed")

    def handle(self, message: dict) -> str:
        """Run one message's run, then hold its window if it left one; return the outcome."""
        body = json.loads(message["Body"])
        receipt = message["ReceiptHandle"]
        if self.stopping.is_set():
            self._release(receipt)
            return "returned"
        self.protection.set(True)
        keeper = VisibilityKeeper(self.services.sqs, self.cloud.sqs_queue_url, receipt,
                                  self.cloud.visibility_timeout_s)
        try:
            outcome = self._run(body)
        except Exception:  # pylint: disable=broad-except  # its job is put back in line
            log.exception("Run %s crashed", body.get("run"))
            outcome = "crashed"
            self._recover_own()
        keeper.stop()
        # Deleted only once the outcome is saved, so a worker that dies mid-run gives it back
        self.services.sqs.delete_message(QueueUrl=self.cloud.sqs_queue_url,
                                         ReceiptHandle=receipt)
        self.services.runs.finished(body["run"], outcome)
        current = self.current
        if current is not None:
            self._dispatch_more(current)
            self._hold(current)
        self._finish_idle()
        return outcome

    def _run(self, body: dict) -> str:
        """Do the fill or submit a message asks for; return how it ended."""
        user_id, job_id = body["user"], body["job"]
        store = self.services.store_for(user_id)
        if store is None:
            return "gone"
        agent = AgentWorker(store, AnswerBank(store), self.config)
        agent.stopping = self.stopping  # stopping the worker stops the run at its next field
        self.current = Current(user_id, job_id, store, agent)
        if body["kind"] == SUBMIT:
            return self._submit(body["run"])
        if body["kind"] == FILL:
            return self._fill(body["run"])
        log.warning("Unknown run kind %r", body["kind"])
        return "unknown"

    def _fill(self, run_id: str) -> str:
        """Claim the queued job if this message is still its dispatch, and fill it."""
        current = self.current
        store, agent = current.store, current.agent
        with store.tx() as db:
            job = jobs.find(db, current.job_id)
            if job is None:
                return "gone"
            internal = job["internal"]
            if self._recover(db, job):
                internal["dispatchId"] = run_id  # this message takes the job up again
            if job.get("state") != JobState.QUEUED or internal.get("dispatchId") != run_id:
                return "stale"
            internal["dispatchId"] = None
            if db.state.get("paused"):
                return "paused"  # resuming sends it again
            internal["attempts"] = int(internal.get("attempts") or 0) + 1
            if internal["attempts"] > self.cloud.max_run_attempts:
                internal["attempts"] = 0
                agent.outcomes.to_failed(db, job, TOO_MANY_TRIES.format(
                    self.cloud.max_run_attempts))
                return "failed"
            jobs.reset_progress(job)
            job["question"] = None
            internal["question"] = None
            claimed = agent.claim(job)
            internal["workerId"] = self.id
        self._started(run_id)
        state = agent.run_job(current.job_id, claimed)
        # Only runs that crash the worker count toward MAX_RUN_ATTEMPTS
        with store.tx() as db:
            job = jobs.find(db, current.job_id)
            if job is not None and (job.get("state") != JobState.QUEUED
                                    or self.stopping.is_set()):
                job["internal"]["attempts"] = 0
        return state or "cancelled"

    def _submit(self, run_id: str) -> str:
        """Finish a submit the API claimed: fill the form again, then press Submit."""
        current = self.current
        with current.store.tx() as db:
            job = jobs.find(db, current.job_id)
            if job is None:
                return "gone"
            internal = job["internal"]
            if job.get("state") != JobState.RUNNING or internal.get("runId") != run_id \
                    or internal.get("cancelRequested"):
                return "stale"
            internal["workerId"] = self.id
        self._started(run_id)
        current.agent._active.add(run_id)  # pylint: disable=protected-access  # as claim() would
        try:
            Submitter(current.store, current.agent, self.config).finish(current.job_id, run_id)
            return "submitted"
        except ApiError as error:
            with current.store.tx() as db:
                job = jobs.find(db, current.job_id)
                if job is not None:
                    job["internal"]["submitOutcome"] = {
                        "runId": run_id, "status": error.status, "code": error.code,
                        "message": error.message}
            return error.code

    def _recover(self, db, job: dict) -> bool:
        """Take back a job whose worker died; return True if it went back in line."""
        if job.get("state") != JobState.RUNNING:
            return False
        owner = job["internal"].get("workerId")
        if not owner or owner == self.id or self.services.fleet.is_alive(owner):
            return False
        return jobs.recover_orphan(db, job, self.current.store.now())

    def _recover_own(self) -> None:
        """After a crash in this worker: put the current job back as if the worker had died."""
        current = self.current
        if current is None:
            return
        with current.store.tx() as db:
            job = jobs.find(db, current.job_id)
            if job is not None and job["internal"].get("workerId") == self.id:
                jobs.recover_orphan(db, job, current.store.now())

    def _hold(self, current: Current) -> None:
        """Keep the job's filled window open while the job still needs it, up to HOLD_TIMEOUT_S."""
        session = current.agent.forms.get(current.job_id)
        if session is None:
            return
        # A holding worker counts as busy, so scale-in leaves it alone while the person reviews
        self._set_state(HOLDING, current)
        deadline = time.monotonic() + self.cloud.hold_timeout_s
        while session.alive:
            time.sleep(HOLD_CHECK_S)
            with current.store.tx() as db:
                job = jobs.find(db, current.job_id)
                state = job.get("state") if job is not None else None
                is_mine = job is not None and job["internal"].get("workerId") == self.id
            if state == JobState.RUNNING and is_mine:
                continue  # a submit is going through this window: let it finish
            if not is_mine or state not in HELD_STATES or self.stopping.is_set() \
                    or time.monotonic() > deadline:
                break
        if session.alive:
            session.close()
        with current.store.tx() as db:
            job = jobs.find(db, current.job_id)
            if job is not None and job["internal"].get("workerId") == self.id:
                jobs.forget_window(job, current.store.now_iso(), jobs.WINDOW_RELEASED)
                job["internal"]["workerId"] = None

    def _started(self, run_id: str) -> None:
        """Note that this worker runs `run_id` now."""
        self._set_state(RUNNING, self.current)
        self.services.runs.started(run_id, self.id)

    def _dispatch_more(self, current: Current) -> None:
        """The run freed a place in the user's day: send their next queued jobs."""
        try:
            self.services.dispatcher.dispatch_queued(current.user_id, current.store)
        except Exception:  # pylint: disable=broad-except  # the API sends them on its next wake
            log.exception("Couldn't dispatch more jobs for the user")

    def _finish_idle(self) -> None:
        """Clear the current run and go back to idle."""
        current, self.current = self.current, None
        if current is not None:
            with current.store.tx() as db:
                job = jobs.find(db, current.job_id)
                if job is not None and job["internal"].get("workerId") == self.id \
                        and job.get("state") != JobState.RUNNING:
                    job["internal"]["workerId"] = None
        if not self.stopping.is_set():
            self._set_state(IDLE)
        self.protection.set(False)

    def _set_state(self, state: str, current: Current | None = None) -> None:
        """Record the worker's state in the fleet table."""
        self.state = state
        try:
            self.services.fleet.set_state(self.id, state, current and current.user_id,
                                          current and current.job_id)
        except Exception:  # pylint: disable=broad-except  # the next heartbeat tries again
            log.exception("Couldn't record the worker's state")

    def _release(self, receipt: str) -> None:
        """Give a message back to the queue right away (the worker is stopping)."""
        try:
            self.services.sqs.change_message_visibility(
                QueueUrl=self.cloud.sqs_queue_url, ReceiptHandle=receipt, VisibilityTimeout=0)
        except Exception:  # pylint: disable=broad-except  # it comes back after its timeout
            log.exception("Couldn't release a message")
