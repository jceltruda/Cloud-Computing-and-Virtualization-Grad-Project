"""Serves files from the data folder: GET /screenshots/{name}, behind each screenshotUrl."""
import re

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse

from server.errors import not_found
from server.store import Store, get_store

router = APIRouter()

SCREENSHOT_NAME = re.compile(r"^[A-Za-z0-9_-]+\.png$")


@router.get("/screenshots/{name}")
def get_screenshot(name: str, store: Store = Depends(get_store)):
    """Return one screenshot; 404 for a name that isn't a screenshot file."""
    if not SCREENSHOT_NAME.match(name):
        raise not_found("Screenshot")
    path = store.local_file("screenshots", name)
    if path is None:
        raise not_found("Screenshot")
    return FileResponse(path, media_type="image/png")
