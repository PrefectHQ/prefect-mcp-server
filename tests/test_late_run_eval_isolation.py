"""Exercise the late-run fixture lifecycle without starting a server or an agent."""

from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from shutil import copyfile
from unittest.mock import AsyncMock

import pytest
from prefect.settings import PREFECT_API_URL, get_current_settings, temporary_settings

pytest_plugins = ["pytester"]


def test_late_runs_start_with_only_their_own_noise(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients = {}

    @contextmanager
    def harness():
        url = f"https://scenario-{len(clients)}.invalid/api"
        clients[url] = AsyncMock(api_url=url)
        with temporary_settings(updates={PREFECT_API_URL: url}):
            yield

    @asynccontextmanager
    async def get_client():
        yield clients[get_current_settings().api.url]

    monkeypatch.setattr("prefect.testing.utilities.prefect_test_harness", harness)
    monkeypatch.setattr("logfire.configure", lambda **kwargs: None)
    monkeypatch.setattr("logfire.instrument_pydantic_ai", lambda: None)
    monkeypatch.setattr("evals.conftest.get_client", get_client)

    # Collect the real fixture hierarchy on a single worker, without the live
    # evaluation suite's provider credentials or model calls.
    pytester.makeconftest(
        "from evals.conftest import prefect_client, prefect_mcp_server, tool_call_spy"
    )
    folder = pytester.mkdir("late_runs")
    source = Path(__file__).resolve().parents[1] / "evals" / "late_runs" / "conftest.py"
    copyfile(source, folder / "conftest.py")
    (folder / "test_scenarios.py").write_text(
        """
import pytest
from prefect.client.schemas.actions import WorkPoolCreate
from prefect.settings import get_current_settings

@pytest.mark.parametrize("pool", ["workerless", "healthy"])
async def test_scenario(prefect_client, prefect_mcp_server, pool):
    assert prefect_mcp_server.env["PREFECT_API_URL"] == prefect_client.api_url
    assert get_current_settings().api.url == prefect_client.api_url
    calls = prefect_client.create_work_pool.await_args_list
    names = {call.kwargs["work_pool"].name for call in calls}
    assert names and names.isdisjoint({"workerless", "healthy"})
    await prefect_client.create_work_pool(work_pool=WorkPoolCreate(name=pool, type="process"))
"""
    )

    result = pytester.runpytest_inprocess(
        "-q",
        "-o",
        "asyncio_mode=auto",
        "-o",
        "asyncio_default_fixture_loop_scope=function",
    )
    result.assert_outcomes(passed=2)
    assert len(clients) == 2
