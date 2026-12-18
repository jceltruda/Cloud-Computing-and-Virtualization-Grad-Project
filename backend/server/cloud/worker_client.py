"""The API's side of talking to a worker: forwarded requests and the live view's stream."""
import json
from typing import AsyncIterator

import httpx
import websockets

from server.errors import ApiError
from server.live.page_stream import BrowserGone

TOKEN_HEADER = "X-Worker-Token"
REQUEST_TIMEOUT_S = 58.0  # under CloudFront's 60 s wait for the API's answer
CONNECT_TIMEOUT_S = 5.0


class WorkerUnreachable(Exception):
    """The worker didn't answer, or no longer holds the job's window."""


def job_path(user_id: str, job_id: str, action: str) -> str:
    """Return the worker's path for one job's action."""
    return f"/internal/{user_id}/jobs/{job_id}/{action}"


def forward(address: str, token: str, path: str, body: dict | None = None) -> dict:
    """POST to a worker and return its JSON; raise WorkerUnreachable if it lost the window."""
    try:
        response = httpx.post(address.rstrip("/") + path, json=body or {},
                              headers={TOKEN_HEADER: token},
                              timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=CONNECT_TIMEOUT_S))
    except httpx.HTTPError as error:
        raise WorkerUnreachable(str(error)) from error
    if response.status_code < 400:
        return response.json()
    try:
        error = response.json()
    except ValueError as exc:
        raise WorkerUnreachable(f"HTTP {response.status_code}") from exc
    if error.get("code") == "window_gone":
        raise WorkerUnreachable(error.get("message", ""))
    raise ApiError(response.status_code, error.get("code", "worker_error"),
                   error.get("message", ""), error.get("details") or {})


class RemotePageStream:
    """A PageStream relayed from the worker that holds the page (see routes.live)."""

    def __init__(self, socket):
        self._socket = socket

    @classmethod
    async def open(cls, address: str, token: str, path: str) -> "RemotePageStream":
        """Connect to the worker's live view socket for a job."""
        url = "ws" + address.rstrip("/").removeprefix("http") + path
        try:
            socket = await websockets.connect(url, additional_headers={TOKEN_HEADER: token},
                                              max_size=None, open_timeout=CONNECT_TIMEOUT_S)
        except (OSError, TimeoutError, websockets.WebSocketException) as error:
            raise BrowserGone(f"Couldn't reach the worker: {error}") from error
        return cls(socket)

    async def frames(self) -> AsyncIterator[bytes]:
        """Yield the worker's JPEG frames until its socket closes."""
        try:
            async for message in self._socket:
                if isinstance(message, bytes):
                    yield message
        except websockets.WebSocketException:
            pass
        raise BrowserGone("The browser closed.")

    async def send_input(self, event: dict) -> None:
        """Pass one input event to the worker."""
        try:
            await self._socket.send(json.dumps(event))
        except websockets.WebSocketException as error:
            raise BrowserGone("The browser closed.") from error

    async def close(self) -> None:
        """Close the connection to the worker (its browser stays open)."""
        try:
            await self._socket.close()
        except (websockets.WebSocketException, OSError):
            pass
