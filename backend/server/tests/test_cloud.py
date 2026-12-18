"""Tests the distributed setup: Postgres docs, S3 files, the SQS queue and worker nodes."""
import json
import os
import socket
import threading
import time

import psycopg
import pytest
import uvicorn
from moto import mock_aws

from server.app import create_app
from server.cloud.controller import Controller, wanted_workers
from server.cloud.dispatch import FILL
from server.cloud.services import build_services
from server.cloud.worker_app import create_worker_app
from server.cloud.worker_node import WorkerNode
from server.config import load_config
from server.storage import CloudStorage
from server.store import Store
from server.tests.clerk_helpers import ALICE, ORIGIN, FakeClerkUsers, fake_verifier, token
from server.tests.clerk_helpers import signed_in_client
from server.tests.job_helpers import (FAKE_URL, SECOND_URL, add_job, apply, job_detail,
                                      seed_fake_form_answers, set_up_profile, wait_for_state,
                                      wait_until)

# A Postgres these tests may wipe (see infra/README.md); S3 and SQS are moto's fakes
DATABASE_URL = os.getenv("TEST_DATABASE_URL",
                         "postgresql://autoapply:test@localhost:55432/autoapply")
TOKEN = "test-worker-token"


def _database_up() -> bool:
    """Return True if the test database answers."""
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=3):
            return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _database_up(), reason=f"no Postgres at {DATABASE_URL}")


def _free_port() -> int:
    """Return a free TCP port."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(name="aws")
def fixture_aws(monkeypatch, server_env):  # pylint: disable=unused-argument  # sets the env
    """moto's S3 and SQS, an empty database, and the env of a distributed API."""
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    for name, value in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                        "AWS_REGION": "us-east-1", "DATABASE_URL": DATABASE_URL,
                        "AUTOAPPLY_ROLE": "api", "WORKER_TOKEN": TOKEN,
                        "SQS_VISIBILITY_TIMEOUT_S": "30", "WORKER_HEARTBEAT_S": "1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        import boto3  # pylint: disable=import-outside-toplevel
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="files")
        queue = boto3.client("sqs", region_name="us-east-1").create_queue(QueueName="jobs")
        monkeypatch.setenv("S3_BUCKET", "files")
        monkeypatch.setenv("SQS_QUEUE_URL", queue["QueueUrl"])
        yield


@pytest.fixture(name="cloud")
def fixture_cloud(aws, tmp_path):  # pylint: disable=unused-argument  # starts moto
    """A distributed API app (Alice signed in) and a way to start worker nodes beside it."""
    config = load_config(tmp_path / "api")
    config.allowed_origins = (ORIGIN,)
    config.submit_real_form = True
    app = create_app(config=config, start_worker=False, verifier=fake_verifier())
    app.state.accounts.clerk_users = FakeClerkUsers()
    alice = app.state.accounts.get(ALICE)
    app.state.store, app.state.answer_bank = alice.store, alice.bank
    nodes, servers = [], []

    def start_worker(serve: bool = True) -> WorkerNode:
        """Start a worker node with its own cache folder (and app, unless serve is False)."""
        worker_config = load_config(tmp_path / f"worker{len(nodes)}")
        worker_config.submit_real_form = True
        worker_config.cloud.role = "worker"
        services = build_services(worker_config, CloudStorage(worker_config))
        port = _free_port()
        node = WorkerNode(services, f"worker-{len(nodes)}", f"http://127.0.0.1:{port}")
        nodes.append(node)
        if not serve:
            services.fleet.register(node.id, node.address)
            return node
        server = uvicorn.Server(uvicorn.Config(create_worker_app(node), host="127.0.0.1",
                                               port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        servers.append((server, thread))
        assert wait_until(lambda: server.started, 15)
        return node

    with signed_in_client(app) as client:
        yield app, client, start_worker
    for node in nodes:
        node.stopping.set()
        if node.current is not None:
            node.current.agent.close_forms_for_tests()
    for server, thread in servers:
        server.should_exit = True
        thread.join(60)


def _services(app):
    """Return the API's CloudServices."""
    return app.state.controller.services


def _receive(app) -> dict | None:
    """Take one message off the queue (as a worker would), or None."""
    services = _services(app)
    reply = services.sqs.receive_message(QueueUrl=services.config.cloud.sqs_queue_url,
                                         MaxNumberOfMessages=1, WaitTimeSeconds=0)
    messages = reply.get("Messages", [])
    return messages[0] if messages else None


# ----- shared storage -----

def test_docs_are_shared_and_serialized_across_processes(aws, tmp_path):  # pylint: disable=unused-argument
    """Two stores of one user (as in two containers) see each other's writes, one tx at a time."""
    config = load_config(tmp_path)
    first, second = CloudStorage(config), CloudStorage(config)
    stores = [first.store(ALICE), second.store(ALICE)]

    def bump(store: Store) -> None:
        for _ in range(25):
            with store.tx() as db:
                count = db.state.get("count", 0)
                time.sleep(0.001)
                db.state["count"] = count + 1
    threads = [threading.Thread(target=bump, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert stores[0].read("state")["count"] == 50
    assert first.exists(ALICE) and second.ids() == [ALICE]


def test_files_outlive_the_container_that_wrote_them(aws, tmp_path):  # pylint: disable=unused-argument
    """A file saved by one container is fetched from S3 by another with an empty cache."""
    writer = CloudStorage(load_config(tmp_path / "a")).store(ALICE)
    writer.dir("screenshots")
    writer.path("screenshots", "job-1-result.png").write_bytes(b"png")
    assert writer.save_file("screenshots", "job-1-result.png")
    reader = CloudStorage(load_config(tmp_path / "b")).store(ALICE)
    assert reader.local_file("screenshots", "job-1-result.png").read_bytes() == b"png"
    reader.delete_file("screenshots", "job-1-result.png")
    assert CloudStorage(load_config(tmp_path / "c")).store(ALICE).local_file(
        "screenshots", "job-1-result.png") is None


def test_deleting_an_account_refuses_it_everywhere(cloud):
    """DELETE /account wipes the docs and every API process refuses the user afterwards."""
    app, client, _start_worker = cloud
    assert client.delete("/api/account").status_code == 204
    storage = app.state.accounts.storage
    assert storage.is_deleted(ALICE)
    assert storage.store(ALICE).read("profile")["firstName"] == ""
    assert client.get("/api/session").status_code == 401


# ----- the queue -----

@pytest.mark.e2e
def test_two_workers_fill_at_once_and_submit_goes_to_the_window_holder(cloud):  # pylint: disable=too-many-locals
    """Jobs fill in parallel on separate workers; Submit and the live view reach the right one."""
    app, client, start_worker = cloud
    set_up_profile(client)
    seed_fake_form_answers(app)
    nodes = [start_worker(), start_worker()]
    first, second = add_job(client, FAKE_URL), add_job(client, SECOND_URL)
    assert apply(client, first["id"], second["id"])["queued"] == [first["id"], second["id"]]

    for job in (first, second):
        assert wait_for_state(client, job["id"], ("ready",), timeout=90)["state"] == "ready"
    with app.state.store.tx() as db:
        owners = {job["id"]: job["internal"]["workerId"] for job in db.jobs}
    assert set(owners.values()) == {node.id for node in nodes}
    with _services(app).storage.pool.connection() as conn:
        rows = conn.execute(
            "SELECT worker_id, started_at IS NOT NULL, outcome FROM runs").fetchall()
    assert sorted(rows) == sorted((node.id, True, "ready") for node in nodes)

    live_url = job_detail(client, first["id"])["liveView"]["url"]
    with client.websocket_connect(live_url, subprotocols=["autoapply.live", token()]) as live:
        assert live.receive_bytes()[:2] == b"\xff\xd8"  # a JPEG, from the other worker's browser

    application = client.post(f"/api/jobs/{first['id']}/submit")
    assert application.status_code == 200, application.text
    assert application.json()["jobId"] == first["id"]
    holder = next(node for node in nodes if node.id == owners[first["id"]])
    assert wait_until(lambda: holder.state == "idle", 20)
    shot = client.get(f"/api/applications/{application.json()['id']}").json()["screenshotUrl"]
    assert client.get(shot).status_code == 200  # saved to S3 by the worker, served by the API


@pytest.mark.e2e
def test_a_submit_without_a_window_goes_through_the_queue(cloud):
    """When no worker holds the window, Submit fills the form again on a worker, then sends it."""
    app, client, start_worker = cloud
    set_up_profile(client)
    seed_fake_form_answers(app)
    node = start_worker()
    job = add_job(client, FAKE_URL)
    apply(client, job["id"])
    wait_for_state(client, job["id"], ("ready",), timeout=90)
    with app.state.store.tx() as db:  # the hold timed out: the window is gone
        db.jobs[0]["internal"]["workerId"] = None
    assert wait_until(lambda: node.state == "idle", 20)

    response = client.post(f"/api/jobs/{job['id']}/submit")
    assert response.status_code == 200, response.text
    assert client.get("/api/applications").json()[0]["jobId"] == job["id"]


def test_stale_and_duplicate_messages_do_nothing(cloud):
    """A cancelled job's message is dropped, and a job is claimed only once."""
    app, client, start_worker = cloud
    set_up_profile(client)
    node = start_worker(serve=False)
    job = add_job(client, FAKE_URL)
    apply(client, job["id"])
    message = _receive(app)
    assert json.loads(message["Body"])["kind"] == FILL
    assert client.post("/api/jobs/cancel", json={"jobIds": [job["id"]]}).status_code == 204
    assert node.handle(message) == "stale"
    assert job_detail(client, job["id"])["state"] == "open"
    assert _receive(app) is None

    apply(client, job["id"])
    message = _receive(app)
    duplicate = dict(message)
    with app.state.store.tx() as db:  # the first copy was taken: the job is no longer queued
        db.jobs[0]["state"] = "running"
        db.jobs[0]["internal"]["workerId"] = node.id
    assert node.handle(duplicate) == "stale"


def test_paused_users_jobs_wait_and_resume_sends_them(cloud):
    """Nothing is sent while paused; resuming sends the queued jobs."""
    app, client, _start_worker = cloud
    set_up_profile(client)
    assert client.post("/api/agent/pause").status_code == 200
    job = add_job(client, FAKE_URL)
    apply(client, job["id"])
    assert _receive(app) is None
    assert client.post("/api/agent/resume").status_code == 200
    assert json.loads(_receive(app)["Body"])["job"] == job["id"]


# ----- failures -----

def _orphan(app, phase: str) -> str:
    """Make Alice's job look claimed by a worker that died mid-run; return the job id."""
    services = _services(app)
    services.fleet.register("dead-worker", "http://10.0.0.1:1")
    with services.storage.pool.connection() as conn:
        conn.execute("UPDATE workers SET user_id = %s, job_id = (SELECT 'x'), "
                     "heartbeat_at = now() - interval '10 minutes'", (ALICE,))
    with app.state.store.tx() as db:
        job = db.jobs[0]
        job.update(state="running", phase=phase)
        job["internal"].update(runId="run-old", workerId="dead-worker")
        job_id = job["id"]
    with services.storage.pool.connection() as conn:
        conn.execute("UPDATE workers SET job_id = %s", (job_id,))
    return job_id


def test_a_dead_workers_fill_is_retried(cloud):
    """A fill whose worker died goes back to the front of the line and is sent again."""
    app, client, _start_worker = cloud
    set_up_profile(client)
    add_job(client, FAKE_URL)
    job_id = _orphan(app, "filling")
    Controller(_services(app)).reap_dead_workers()
    assert job_detail(client, job_id)["state"] == "queued"
    assert json.loads(_receive(app)["Body"])["job"] == job_id
    assert _services(app).fleet.dead() == []


def test_a_dead_workers_submit_is_never_retried(cloud):
    """A submit whose worker died may have been sent: the person checks, nothing re-sends it."""
    app, client, _start_worker = cloud
    set_up_profile(client)
    add_job(client, FAKE_URL)
    job_id = _orphan(app, "submitting")
    Controller(_services(app)).reap_dead_workers()
    detail = job_detail(client, job_id)
    assert detail["state"] == "handoff" and "check the site" in detail["reason"]
    assert _receive(app) is None


def test_a_job_that_keeps_crashing_workers_stops_being_retried(cloud):
    """After MAX_RUN_ATTEMPTS claims that never finished, the job goes back to open."""
    app, client, start_worker = cloud
    set_up_profile(client)
    node = start_worker(serve=False)
    job = add_job(client, FAKE_URL)
    apply(client, job["id"])
    with app.state.store.tx() as db:
        db.jobs[0]["internal"]["attempts"] = node.cloud.max_run_attempts
    assert node.handle(_receive(app)) == "failed"
    detail = job_detail(client, job["id"])
    assert detail["state"] == "open" and "stopped unexpectedly" in detail["reason"]


def test_a_lost_message_is_sent_again(cloud):
    """A run no worker started within two visibility timeouts is sent again."""
    app, client, _start_worker = cloud
    set_up_profile(client)
    job = add_job(client, FAKE_URL)
    apply(client, job["id"])
    assert _receive(app) is not None  # taken, then lost
    with _services(app).storage.pool.connection() as conn:
        conn.execute("UPDATE runs SET enqueued_at = now() - interval '1 hour'")
    Controller(_services(app)).resend_stale_runs()
    resent = json.loads(_receive(app)["Body"])
    assert resent["job"] == job["id"]
    with app.state.store.tx() as db:
        assert db.jobs[0]["internal"]["dispatchId"] == resent["run"]


def test_a_run_waiting_for_a_free_worker_is_not_lost(cloud):
    """While messages still wait in the queue (every worker busy), old runs are left alone."""
    app, client, _start_worker = cloud
    set_up_profile(client)
    job = add_job(client, FAKE_URL)
    apply(client, job["id"])
    with app.state.store.tx() as db:
        run_id = db.jobs[0]["internal"]["dispatchId"]
    with _services(app).storage.pool.connection() as conn:
        conn.execute("UPDATE runs SET enqueued_at = now() - interval '1 hour'")
    for _ in range(7):  # more than MAX_DISPATCHES ticks
        Controller(_services(app)).resend_stale_runs()
    assert job_detail(client, job["id"])["state"] == "queued"
    with app.state.store.tx() as db:
        assert db.jobs[0]["internal"]["dispatchId"] == run_id
    assert json.loads(_receive(app)["Body"])["run"] == run_id
    assert _receive(app) is None  # no duplicates


# ----- scaling -----

def test_wanted_workers_follows_the_queue_within_bounds():
    """One worker per busy worker and waiting job, plus spares, between min and max."""
    assert wanted_workers(queued=0, busy=0, spare=0, low=0, high=12) == 0
    assert wanted_workers(queued=5, busy=2, spare=1, low=0, high=12) == 8
    assert wanted_workers(queued=40, busy=3, spare=0, low=0, high=12) == 12
    assert wanted_workers(queued=0, busy=0, spare=0, low=1, high=12) == 1


class _FakeEcs:  # pylint: disable=too-few-public-methods
    """Just enough of the ECS API for the scaler."""

    def __init__(self, desired: int):
        self.desired = desired

    def describe_services(self, **_kwargs):
        """Return the one service."""
        return {"services": [{"desiredCount": self.desired, "runningCount": self.desired}]}

    def update_service(self, desiredCount, **_kwargs):  # pylint: disable=invalid-name
        """Set the desired count."""
        self.desired = desiredCount


def test_scaler_scales_out_at_once_and_in_after_the_cooldown(cloud):
    """Queued jobs raise the desired count right away; an empty queue lowers it only later."""
    app, client, _start_worker = cloud
    set_up_profile(client)
    controller = Controller(_services(app))
    controller.ecs = _FakeEcs(0)
    controller.cloud.ecs_cluster, controller.cloud.worker_service = "cluster", "worker"
    for url in (FAKE_URL, SECOND_URL):
        apply(client, add_job(client, url)["id"])
    assert controller.scale().desired == 2 and controller.ecs.desired == 2

    while (message := _receive(app)) is not None:  # taken by workers that then finished
        _services(app).runs.finished(json.loads(message["Body"])["run"], "ready")
    controller.cloud.scale_in_cooldown_s = 0.2
    assert controller.scale().desired == 0 and controller.ecs.desired == 2  # cooling down
    time.sleep(0.3)
    controller.scale()
    assert controller.ecs.desired == 0


def test_scaler_counts_a_taken_job_once_while_sqs_counts_lag(cloud):
    """A job a worker took counts as busy only, even while SQS still counts its message."""
    app, client, start_worker = cloud
    set_up_profile(client)
    controller = Controller(_services(app))
    for url in (FAKE_URL, SECOND_URL):
        apply(client, add_job(client, url)["id"])
    node = start_worker(serve=False)
    taken = json.loads(_receive(app)["Body"])
    services = _services(app)
    services.fleet.set_state(node.id, "running", taken["user"], taken["job"])
    services.runs.started(taken["run"], node.id)
    controller.services.sqs = _LaggingSqs(services.sqs, waiting=2)
    assert controller.scale().desired == 2  # one busy worker + one waiting job, not 3


class _LaggingSqs:  # pylint: disable=too-few-public-methods
    """SQS whose approximate counts still show messages workers already took."""

    def __init__(self, sqs, waiting: int):
        self.sqs, self.waiting = sqs, waiting

    def get_queue_attributes(self, **_kwargs):
        """Return the lagging counts."""
        return {"Attributes": {"ApproximateNumberOfMessages": str(self.waiting)}}

    def __getattr__(self, name):
        return getattr(self.sqs, name)
