"""Prefect client module for the MCP server."""

from prefect_mcp_server._prefect_client.automations import get_automations
from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server._prefect_client.concurrency_limits import (
    get_global_concurrency_limits,
)
from prefect_mcp_server._prefect_client.dashboard import fetch_dashboard
from prefect_mcp_server._prefect_client.deployment_activity import (
    get_deployment_activity,
)
from prefect_mcp_server._prefect_client.deployments import get_deployments
from prefect_mcp_server._prefect_client.events import fetch_events
from prefect_mcp_server._prefect_client.execution_plans import call_execution_plan_api
from prefect_mcp_server._prefect_client.flow_runs import (
    get_flow_run,
    get_flow_run_logs,
    get_flow_runs,
)
from prefect_mcp_server._prefect_client.flows import get_flows
from prefect_mcp_server._prefect_client.identity import get_identity
from prefect_mcp_server._prefect_client.rate_limits import get_rate_limits
from prefect_mcp_server._prefect_client.task_runs import get_task_run, get_task_runs
from prefect_mcp_server._prefect_client.work_pools import get_work_pool, get_work_pools

__all__ = [
    "fetch_dashboard",
    "fetch_events",
    "call_execution_plan_api",
    "get_automations",
    "get_deployment_activity",
    "get_deployments",
    "get_flow_run",
    "get_flow_run_logs",
    "get_flow_runs",
    "get_flows",
    "get_global_concurrency_limits",
    "get_identity",
    "get_prefect_client",
    "get_rate_limits",
    "get_task_run",
    "get_task_runs",
    "get_work_pool",
    "get_work_pools",
]
