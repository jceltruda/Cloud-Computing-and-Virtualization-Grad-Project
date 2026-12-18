"""Sample postings for demos and benchmarks, on only when ENABLE_TEST_POSTINGS is true.

A Greenhouse or Ashby link of the company `autoapplytest`, with any job id, opens the repo's
fake form from local files: the agent fills (and submits) it without going online.
"""
import json
import os

from agent.forms.ashby_form import AshbyForm
from agent.forms.base_form import AtsForm
from agent.forms.greenhouse_form import GreenhouseForm
from agent.jobs.job_link import JobLink
from server.config import BACKEND_DIR

TEST_COMPANY = "autoapplytest"
FAKE_FORMS = BACKEND_DIR / "agent" / "tests" / "fake_forms"


def is_sample_posting(link: JobLink) -> bool:
    """Return True for a sample posting while ENABLE_TEST_POSTINGS is on."""
    return os.getenv("ENABLE_TEST_POSTINGS", "").strip().lower() == "true" \
        and link.company.lower() == TEST_COMPANY


def sample_form(link: JobLink) -> AtsForm:
    """Return the fake form for a sample posting."""
    site = "ashby" if link.site == "ashby" else "greenhouse"
    job_data = json.loads((FAKE_FORMS / f"{site}_api.json").read_text(encoding="utf-8"))
    form_class = AshbyForm if site == "ashby" else GreenhouseForm
    return form_class(link, job_data=job_data,
                      url=(FAKE_FORMS / f"{site}_form.html").resolve().as_uri())
