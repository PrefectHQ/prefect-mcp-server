# evals

Scenario-focused tests (evals) for the Prefect MCP server to verify that AI agents can properly interact with Prefect workspaces through the MCP protocol.

## quick start

from root of the repo, run:
```bash
just evals
```

## about evals

evals (evaluation scenarios) test whether ai agents hooked up to the prefect mcp server can satisfy real-world support expectations. they should read like support case reproductions: create the workspace state that represents a customer problem, ask the agent the question a user or support engineer would ask, and verify that the final answer identifies the concrete cause or next action. for example:
- "why did my foo flow fail?" → agent retrieves and explains the stack trace
- "why are runs late on thursdays?" → agent analyzes patterns in deployment schedules
- "debug my ecs tasks" → agent investigates infrastructure-specific issues

protocol behavior belongs in unit tests. evals should prove that the mcp server helps an agent solve a user-facing prefect problem well enough that support could answer, "use the mcp; we have coverage for this class of issue."

## running the suite

From the repo root, run `just evals` (or `uv run pytest evals`).
Each test bootstraps an ephemeral Prefect API via `prefect_test_harness`, mutates it into the
required state, and drives the `prefect_mcp_server` through Pydantic AI.

### configuring model providers

By default, evals use Anthropic models. You can switch providers or override specific models:

```bash
# use openai instead of anthropic
MODEL_PROVIDER=openai just evals

# use specific models (works with any provider)
SIMPLE_AGENT_MODEL=openai:gpt-4o REASONING_AGENT_MODEL=openai:gpt-4.1 just evals

# override just one model
REASONING_AGENT_MODEL=anthropic:claude-opus-5 just evals
```

Provider defaults:
- **anthropic** (default): simple=claude-haiku-4-5, reasoning=claude-sonnet-4-6
- **openai**: simple=gpt-4o, reasoning=gpt-4.1

### required global concurrency check

CI runs `test_agent_checks_global_capacity` once with the default reasoning model,
`anthropic:claude-sonnet-4-6`. The pass threshold is **1 of 1**. The agent must
use `get_global_concurrency_limits` without any tool errors, report the named
limit's active state and exact occupancy, and determine whether four loads can
start together. The local Prefect API has a similarly named staging limit with
different capacity. Only this scenario enables the optional tools on its server.

CI checks the shared pytest report. A missing, skipped, duplicate or failed
required case fails the eval job. Other behavioral failures remain advisory.
Run just this scenario with `uv run --frozen pytest evals/test_global_concurrency_limits.py`.

### with and without served guidance

The `diagnosis` evals give the agent the server's instructions and skills, as Claude
does. To see what they add, run the same cases without them:

```bash
EVAL_SERVED_GUIDANCE=off just evals evals/diagnosis
```

The skill-loading assertion always fails with the guidance off. Compare the answers.

## current evals

| eval | description | status | issue |
|------|-------------|--------|-------|
| **test_agent_checks_global_capacity** | checks whether a batch fits under a named global concurrency limit | ✅ required | - |
| **test_last_failing_flow_run** | verifies agent can identify and describe the last failing flow run | ✅ implemented | - |
| **diagnosis/test_finds_the_failed_task** | verifies agent finds the failed task behind a run that only says `1/3 states failed` | ✅ implemented | - |
| **diagnosis/test_reads_the_end_of_a_long_log** | verifies agent finds a crash's cause at the end of a log too long to return whole | ✅ implemented | - |
| **diagnosis/test_names_the_run_that_holds_the_slot** | verifies agent names the run using a deployment's only slot and ignores a full tag limit | ✅ implemented | - |
| **diagnosis/test_finds_both_causes** | verifies agent reports a paused queue and a full work pool together | ✅ implemented | - |
| **test_list_flows** | verifies agent can list flows in the workspace | ✅ implemented | - |
| **test_flow_run_failure_reason** | verifies agent can identify why a flow run failed | ✅ implemented | [#38](https://github.com/PrefectHQ/prefect-mcp-server/issues/38) |
| **docs/test_latest_release_notes** | verifies agent can report the current stable Prefect OSS release from authoritative release notes | ✅ implemented | - |
| **late_runs/test_unhealthy_work_pool** | verifies agent can diagnose late runs caused by unhealthy work pools (no workers) | ✅ implemented | [#32](https://github.com/PrefectHQ/prefect-mcp-server/issues/32) |
| **late_runs/test_work_pool_concurrency** | verifies agent can diagnose late runs caused by work pool concurrency limits | ✅ implemented | [#32](https://github.com/PrefectHQ/prefect-mcp-server/issues/32) |
| **late_runs/test_work_queue_concurrency** | verifies agent can diagnose late runs caused by work queue concurrency limits | ✅ implemented | [#32](https://github.com/PrefectHQ/prefect-mcp-server/issues/32) |
| **late_runs/test_deployment_concurrency** | verifies agent can diagnose late runs caused by deployment concurrency limits | ✅ implemented | [#32](https://github.com/PrefectHQ/prefect-mcp-server/issues/32) |
| **late_runs/test_tag_concurrency** | verifies agent can diagnose late runs caused by tag-based concurrency limits | ✅ implemented | [#32](https://github.com/PrefectHQ/prefect-mcp-server/issues/32) |
| **late_runs/test_cancel_late_runs** | verifies agent can cancel all late runs for a deployment using the prefect CLI | ✅ implemented | - |
| **late_runs/test_no_late_runs** | negative case: verifies agent correctly identifies when there are NO late runs (doesn't hallucinate problems) | ✅ implemented | - |
| **test_create_reactive_automation** | verifies agent can create reactive automations | ✅ implemented | [#47](https://github.com/PrefectHQ/prefect-mcp-server/pull/47) |
| **test_trigger_deployment_run** | verifies agent can trigger deployment runs with custom parameters | ✅ implemented | - |
| **test_debug_automation_not_firing** | verifies agent can debug why an automation didn't fire due to threshold mismatch | ✅ implemented | [#62](https://github.com/PrefectHQ/prefect-mcp-server/issues/62) |
| **rate_limits/test_cloud_direct** | verifies agent can diagnose rate limiting when user asks about 429 errors (Cloud) | ✅ implemented | [#46](https://github.com/PrefectHQ/prefect-mcp-server/issues/46) |
| **rate_limits/test_cloud_no_throttling** | verifies agent correctly rules out rate limiting when no throttling occurred (Cloud) | ✅ implemented | [#46](https://github.com/PrefectHQ/prefect-mcp-server/issues/46) |
| **rate_limits/test_cloud_correlate_logs** | verifies agent can correlate 429 warnings in flow logs with rate limit data (Cloud) | ✅ implemented | [#46](https://github.com/PrefectHQ/prefect-mcp-server/issues/46) |
| **rate_limits/test_cloud_oauth_cross_workspace** | verifies Cloud OAuth mode can answer support-style questions across consented workspaces | ✅ implemented | - |
| **rate_limits/test_cloud_oauth_single_workspace** | verifies a single-workspace Cloud OAuth user gets a failure diagnosis without any tool call erroring | ✅ implemented | - |

## adding new evals

1. create an issue describing the expectation (see [#27](https://github.com/PrefectHQ/prefect-mcp-server/issues/27))
2. implement the test in `evals/`
3. update this readme with the new eval

## related

- [creating evals meta-issue (#27)](https://github.com/PrefectHQ/prefect-mcp-server/issues/27) - tracks all eval initiatives
