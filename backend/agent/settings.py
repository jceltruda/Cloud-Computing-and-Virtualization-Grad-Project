"""Settings for the agent, read from agent/.env."""
import os
from pathlib import Path

from dotenv import load_dotenv

AGENT_DIR = Path(__file__).parent
load_dotenv(AGENT_DIR / ".env")
# Parameter stores can't hold an empty value, so deployments write "none" for "no key".
if os.getenv("ANTHROPIC_API_KEY", "").strip().lower() == "none":
    del os.environ["ANTHROPIC_API_KEY"]

# Until we trust it, the agent fills real forms but never presses Submit on them.
SUBMIT_REAL_FORM = os.getenv("SUBMIT_REAL_FORM", "false").lower() == "true"

CLAUDE_MODEL = "claude-sonnet-5-5"
CONFIDENCE_THRESHOLD = 90


def has_anthropic_key() -> bool:
    """Return True if an Anthropic API key is set."""
    # Read on every call, not once: the server turns Claude off by clearing the key at runtime
    return bool(os.getenv("ANTHROPIC_API_KEY"))
