"""The worker container's own small API, which the API server calls to act on the job it holds."""
import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import Body, FastAPI, Request, WebSocket

from server.applications.handoff_finisher import HandoffFinisher
from server.applications.submitter import Submitter
from server.cloud.ecs import identity
from server.cloud.services import build_services
from server.cloud.worker_client import TOKEN_HEADER
from server.cloud.worker_node import Current, WorkerNode
from server.config import Config
from server.errors import ApiError, install_error_handlers
from server.routes.live import CLOSE_FORBIDDEN, CLOSE_NO_BROWSER, relay
from server.storage import CloudStorage

log = logging.getLogger(__name__)

WINDOW_GONE = "This worker doesn't hold that job's window anymore."


def run_worker(config: Config) -> None:
    """Serve a worker container's app (which runs the queue loop) until stopped."""
    services = build_services(config, CloudStorage(config))
    worker_id, address = identity(config.cloud)
    log.info("Worker %s starting", worker_id)
    # All interfaces: the API reaches it through the host's mapped port (security group only).
    host = "0.0.0.0"  # nosec B104
    uvicorn.run(create_worker_app(WorkerNode(services, worker_id, address)), host=host,
                port=config.cloud.worker_port, reload=False, workers=1,
                timeout_graceful_shutdown=110)


def create_worker_app(node: WorkerNode) -> FastAPI:
    """Return the worker's app; its lifespan starts and stops `node`."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        node.start()
        try:
            yield
        finally:
            node.stop()

    app = FastAPI(title="AutoApply worker", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    install_error_handlers(app)

    def held(token: str | None, user_id: str, job_id: str) -> Current:
        """Return the worker's current job if it is this one and the caller is the API."""
        if not hmac.compare_digest(token or "", node.cloud.worker_token):
            raise ApiError(403, "forbidden", "Only the API may call a worker.")
        current = node.current
        if current is None or (current.user_id, current.job_id) != (user_id, job_id):
            raise ApiError(409, "window_gone", WINDOW_GONE)
        return current

    @app.get("/health")
    def health():
        """Say the worker is up and what it is doing."""
        return {"ok": True, "id": node.id, "state": node.state}

    @app.post("/internal/{user_id}/jobs/{job_id}/submit")
    def submit(user_id: str, job_id: str, request: Request):
        """Submit the held job, as POST /jobs/:id/submit does."""
        current = held(request.headers.get(TOKEN_HEADER), user_id, job_id)
        return Submitter(current.store, current.agent, node.config).submit(job_id)

    @app.post("/internal/{user_id}/jobs/{job_id}/verification-code")
    def verification_code(user_id: str, job_id: str, request: Request, body: Any = Body(None)):
        """Type an emailed code into the held window."""
        current = held(request.headers.get(TOKEN_HEADER), user_id, job_id)
        code = body.get("code") if isinstance(body, dict) else None
        return HandoffFinisher(current.store, current.agent).enter_code(job_id, code)

    @app.post("/internal/{user_id}/jobs/{job_id}/mark-submitted")
    def mark_submitted(user_id: str, job_id: str, request: Request):
        """Record the held job as finished by the person."""
        current = held(request.headers.get(TOKEN_HEADER), user_id, job_id)
        return HandoffFinisher(current.store, current.agent).mark_submitted(job_id)

    @app.websocket("/internal/{user_id}/jobs/{job_id}/live")
    async def live(socket: WebSocket, user_id: str, job_id: str):
        """Stream the held window, for the API to relay to the person."""
        await socket.accept()
        try:
            current = held(socket.headers.get(TOKEN_HEADER.lower()), user_id, job_id)
        except ApiError as error:
            await socket.close(CLOSE_FORBIDDEN if error.status == 403 else CLOSE_NO_BROWSER)
            return
        stream = await current.agent.live.open_stream(job_id)
        if stream is None:
            await socket.close(CLOSE_NO_BROWSER, "This job has no open browser.")
            return
        await relay(socket, stream)

    return app
