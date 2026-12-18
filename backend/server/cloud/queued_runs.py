"""The API's stand-in for a user's AgentWorker when queue workers do the runs."""
import asyncio
import time

from server import jobs
from server.answer_bank import AnswerBank
from server.applications import records
from server.applications.handoff_finisher import HandoffFinisher
from server.applications.submitter import NOT_READY, SUBMIT_CANCELLED, Submitter
from server.cloud.dispatch import SUBMIT
from server.cloud.services import CloudServices
from server.cloud.worker_client import (RemotePageStream, WorkerUnreachable, forward,
                                        job_path)
from server.errors import ApiError, not_found
from server.jobs import JobState
from server.live.page_stream import BrowserGone, PageStream
from server.runs.job_outcomes import JobOutcomes
from server.store import Store, new_id

SUBMIT_WAIT_S = 50.0
POLL_S = 1.0
SUBMIT_PENDING = ("The form window had closed, so a worker is filling the form again to submit "
                  "it. This can take a few minutes; it moves to Applications once it is sent.")
QUEUE_DOWN = "The job queue can't be reached right now. Try again in a minute."


class QueuedRuns:
    """One user's runs: fills go to the queue, actions on a held window go to its worker."""

    def __init__(self, user_id: str, store: Store, bank: AnswerBank, services: CloudServices):
        self.user_id = user_id
        self.store = store
        self.services = services
        self.config = services.config
        self.outcomes = JobOutcomes(store, bank, self.config)
        self.live = self  # routes.live asks `worker.live` for a stream

    def start(self) -> None:
        """Nothing runs here."""

    def stop(self) -> None:
        """Nothing runs here."""

    def cancel_current(self) -> None:
        """Workers notice a cancelled or deleted job by themselves."""

    def close_forms(self) -> None:
        """Workers close windows whose job is gone by themselves."""

    def wake(self) -> None:
        """Send the user's queued jobs to the queue."""
        self.services.dispatcher.dispatch_queued(self.user_id, self.store)

    def held_form(self, job_id: str) -> None:  # pylint: disable=unused-argument
        """No window is ever held in the API."""
        return None

    def claim(self, job: dict, phase: str = "opening") -> str:
        """Mark `job` running under a new run id (call inside the tx that checked it)."""
        run_id = new_id("run")
        job.update(state=JobState.RUNNING, phase=phase, currentField=None)
        job["internal"].update(runId=run_id, cancelRequested=False, workerId=None)
        return run_id

    def submit(self, job_id: str) -> dict:
        """Submit a `ready` job: on its held window, or through the queue."""
        if not self.config.submit_real_form:
            return Submitter(self.store, self, self.config).submit(job_id)
        try:
            return self._forward(job_id, "submit")
        except WorkerUnreachable:
            return self._submit_queued(job_id)

    def enter_code(self, job_id: str, code) -> dict:
        """Type an emailed code into the job's watched window."""
        try:
            return self._forward(job_id, "verification-code", {"code": code})
        except WorkerUnreachable:
            return HandoffFinisher(self.store, self).enter_code(job_id, code)

    def mark_submitted(self, job_id: str) -> dict:
        """Record a `handoff` job the person finished themselves."""
        try:
            return self._forward(job_id, "mark-submitted")
        except WorkerUnreachable:
            return HandoffFinisher(self.store, self).mark_submitted(job_id)

    async def open_stream(self, job_id: str) -> PageStream | None:
        """Return the live view relayed from the job's worker, or None."""
        address = await asyncio.to_thread(self._owner, job_id)
        if address is None:
            return None
        try:
            return await RemotePageStream.open(address, self.services.token,
                                               job_path(self.user_id, job_id, "live"))
        except BrowserGone:
            return None

    def _owner(self, job_id: str) -> str | None:
        """Return the address of the live worker holding the job's window, or None."""
        with self.store.tx() as db:
            job = jobs.find(db, job_id)
            worker_id = job["internal"].get("workerId") if job is not None else None
        return self.services.fleet.address(worker_id)

    def _forward(self, job_id: str, action: str, body: dict | None = None) -> dict:
        """Run an action on the job's worker; raise WorkerUnreachable if there is none."""
        address = self._owner(job_id)
        if address is None:
            raise WorkerUnreachable("no worker holds the window")
        return forward(address, self.services.token, job_path(self.user_id, job_id, action), body)

    def _submit_queued(self, job_id: str) -> dict:
        """Queue a submit that fills the form again first, and wait a while for its outcome."""
        with self.store.tx() as db:
            job = jobs.find(db, job_id)
            if job is None or job.get("state") != JobState.READY:
                raise ApiError(409, "not_ready", NOT_READY)
            run_id = self.claim(job, phase="submitting")
        try:
            self.services.dispatcher.send(self.user_id, job_id, SUBMIT, run_id)
        except Exception as error:  # pylint: disable=broad-except  # the job goes back to ready
            with self.store.tx() as db:
                job = jobs.find(db, job_id)
                if job is not None and job["internal"].get("runId") == run_id:
                    job.update(state=JobState.READY, phase=None)
                    job["internal"]["runId"] = None
            raise ApiError(503, "queue_unavailable", QUEUE_DOWN) from error
        deadline = time.monotonic() + SUBMIT_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(POLL_S)
            outcome = self._submit_outcome(job_id, run_id)
            if outcome is not None:
                return outcome
        raise ApiError(409, "submit_pending", SUBMIT_PENDING)

    def _submit_outcome(self, job_id: str, run_id: str) -> dict | None:
        """Return the Application once the queued submit is recorded, raise its error, or None."""
        with self.store.tx() as db:
            record = records.recorded_for(db, job_id)
            if record is not None:
                return records.to_summary(record, self.store.now())
            job = jobs.find(db, job_id)
            if job is None:
                raise not_found("Job")
            outcome = job["internal"].get("submitOutcome") or {}
            if outcome.get("runId") == run_id:
                raise ApiError(outcome["status"], outcome["code"], outcome["message"])
            if job.get("state") != JobState.RUNNING or job["internal"].get("runId") != run_id:
                raise ApiError(409, "submit_cancelled", SUBMIT_CANCELLED)
        return None
