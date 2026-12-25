"""Test setup: rubric planner, mongomock, temp invoice upload directory."""
import os
import tempfile
import uuid
from pathlib import Path

import mongomock
import pytest

_TMP = Path(tempfile.mkdtemp(prefix="crm_agent_tests_"))
os.environ.update(
    {
        "APP_ENV": "test",
        "AGENT_LLM_PROVIDER": "mock",
        "ASKDOCS_URL": "",
        "INVOICE_API_URL": "",
        "INVOICE_UPLOAD_DIR": str(_TMP / "invoices"),
        "MONGO_URL": "mongodb://localhost:27019",
    }
)

from crm_agent.config import get_settings  # noqa: E402

get_settings.cache_clear()

from crm_agent.agent import AgentService  # noqa: E402
from crm_agent.store import CRMStore  # noqa: E402
from crm_agent.tools import CRMTools  # noqa: E402


@pytest.fixture()
def settings():
    return get_settings().model_copy(
        update={"agent_llm_provider": "mock", "askdocs_url": "", "invoice_api_url": "", "invoice_upload_dir": _TMP / "invoices"}
    )


@pytest.fixture()
def store():
    db = mongomock.MongoClient()[f"test_{uuid.uuid4().hex[:8]}"]
    s = CRMStore(db)
    s.reset(seed=True)
    return s


@pytest.fixture()
def tools(store, settings):
    (_TMP / "invoices").mkdir(parents=True, exist_ok=True)
    return CRMTools(store, settings)


@pytest.fixture()
def service(store, tools, settings):
    return AgentService(store, tools, settings=settings)


@pytest.fixture()
def upload_dir(settings):
    path = Path(settings.invoice_upload_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path
