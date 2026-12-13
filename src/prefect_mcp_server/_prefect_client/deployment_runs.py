"""Cloud requests for starting a single deployment run."""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import httpx
from fastmcp import Context
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_http_request
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from prefect.client.schemas.objects import StateType
from pydantic import HttpUrl

from prefect_mcp_server import cloud_oauth
from prefect_mcp_server.writes import WriteResult

_RESOURCE = "https://prefect.fastmcp.app/mcp"
_API = "https://api.prefect.cloud"
_SHORT_LITERAL = re.compile(r"[A-Za-z0-9 ._:/+-]{0,160}")


class Rejected(Exception):
    """Only server-authored, safe reasons may cross this boundary."""

    def __init__(self, kind: Literal["rule", "permission"], reason: str):
        self.kind = kind
        self.reason = reason


def parse_timestamp(value: str) -> datetime:
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        raise ValueError("Expected a timestamp with an offset")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def confirmation_label(value: object) -> str:
    """Require a recognizable literal name before presenting a target."""
    if (
        not isinstance(value, str)
        or not _SHORT_LITERAL.fullmatch(value)
        or not value.strip()
    ):
        raise Rejected("rule", "short literal names required for confirmation")
    return value


@dataclass(frozen=True, repr=False)
class Grant:
    token: str
    actor: UUID
    session: UUID
    grant_id: UUID
    account: UUID
    workspace: UUID
    workspace_handle: str
    expires: int
    account_handle: str | None = None

    @property
    def confirmation_workspace(self) -> str:
        """Display the verified account and workspace together for every action."""
        account = (
            f'"{self.account_handle}" ({self.account})'
            if self.account_handle is not None
            else str(self.account)
        )
        return (
            f'Account {account}\nWorkspace "{self.workspace_handle}" ({self.workspace})'
        )

    def client(self) -> httpx.AsyncClient:
        # A write must never fall back to a profile, API key or header override.
        return httpx.AsyncClient(
            base_url=f"{_API}/api/accounts/{self.account}/workspaces/{self.workspace}/",
            headers={"Authorization": f"Bearer {self.token}"},
            follow_redirects=False,
            trust_env=False,
            timeout=10,
        )


async def authorize(ctx: Context, workspace_id: UUID) -> Grant:
    return await _authorize(ctx, workspace_id, "prefect-cloud:runs:write")


async def authorize_configuration(ctx: Context, workspace_id: UUID) -> Grant:
    return await _authorize(ctx, workspace_id, "prefect-cloud:configuration:write")


async def _authorize(
    ctx: Context,
    workspace_id: UUID,
    scope: Literal["prefect-cloud:runs:write", "prefect-cloud:configuration:write"],
) -> Grant:
    """Require a live authenticated HTTP request to the hosted Cloud resource."""
    settings = cloud_oauth.settings
    auth = ctx.fastmcp.auth
    if (
        not settings.enabled
        or settings.environment != "prod"
        or settings.auth_token_key is not None
        or settings.resolved_api_base_url != _API
        or settings.resolved_auth_base_url != _API
        or settings.resolved_authorization_server != _API
        or settings.resolved_resource_url != _RESOURCE
        or not isinstance(auth, cloud_oauth.PrefectCloudRemoteAuthProvider)
    ):
        raise Rejected("permission", "hosted Cloud OAuth")
    verifier = auth.token_verifier
    if (
        not isinstance(verifier, JWTVerifier)
        or verifier.public_key is not None
        or verifier.issuer != _API
        or verifier.jwks_uri != f"{_API}/auth/mcp/oauth/jwks.json"
        or verifier.algorithm != "RS256"
        or verifier.audience != _RESOURCE
    ):
        raise Rejected("permission", "verified Cloud issuer and resource")

    request = get_http_request()
    user = request.scope.get("user")
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    if (
        not isinstance(user, AuthenticatedUser)
        or not isinstance(user.access_token, AccessToken)
        or scheme.lower() != "bearer"
        or not bearer
        or bearer != user.access_token.token
    ):
        raise Rejected("permission", "authenticated Cloud request")
    verified = await auth.verify_token(bearer)
    if (
        not verified
        or verified.token != bearer
        or verified.claims != user.access_token.claims
        or set(verified.scopes) != set(user.access_token.scopes)
    ):
        raise Rejected("permission", "verified Cloud access token")
    claims = verified.claims
    if (
        claims.get("iss") != _API
        or claims.get("aud") != _RESOURCE
        or not verified.expires_at
        or verified.expires_at <= time.time()
        or claims.get("exp") != verified.expires_at
        or not claims.get("session_id")
        or not claims.get("actor_id")
        or not claims.get("mcp_grant_id")
        or claims.get("grant_type") == "client_credentials"
        or claims.get("service_account_id")
    ):
        raise Rejected("permission", "current individual Cloud session")
    required = {"prefect-cloud:workspaces", scope}
    if not required.issubset(verified.scopes) or not required.issubset(
        claims.get("scope", "").split()
    ):
        raise Rejected("permission", f"prefect-cloud:workspaces and {scope}")
    ids = claims.get("mcp_workspace_ids")
    if not isinstance(ids, list) or str(workspace_id) not in ids:
        raise Rejected("permission", "workspace in token scope")
    actor = UUID(claims["actor_id"])
    session = UUID(claims["session_id"])
    grant_id = UUID(claims["mcp_grant_id"])
    if not all(value.int for value in (actor, session, grant_id)):
        raise Rejected("permission", "current individual Cloud session")
    workspaces = await cloud_oauth.list_authorized_workspaces(bearer)
    matches = [w for w in workspaces if w.workspace_id == workspace_id]
    if len(matches) != 1:
        raise Rejected("permission", "workspace in current OAuth grant")
    workspace = matches[0]
    return Grant(
        bearer,
        actor,
        session,
        grant_id,
        workspace.account_id,
        workspace_id,
        confirmation_label(workspace.workspace_handle),
        verified.expires_at,
        account_handle=(
            confirmation_label(workspace.account_handle)
            if workspace.account_handle is not None
            else None
        ),
    )


@dataclass(frozen=True, repr=False)
class Preview:
    deployment_id: UUID
    deployment_name: str
    flow_id: UUID
    version: UUID | None
    updated: str
    parameters: str


_SCHEMA_KEYS = frozenset(
    "type title description position default examples example enum const required "
    "minLength maxLength minimum maximum exclusiveMinimum exclusiveMaximum multipleOf "
    "minItems maxItems uniqueItems minProperties maxProperties pattern format nullable "
    "properties items additionalProperties $defs definitions $ref anyOf allOf oneOf".split()
)


def _check_parameters(
    value: Any, schema: dict[str, Any], root: dict[str, Any], depth: int = 0
) -> None:
    """Check every possible branch before displaying literal parameters."""
    if (
        depth > 8
        or not isinstance(schema, dict)
        or not schema
        or schema.keys() - _SCHEMA_KEYS
        or schema.get("format") not in {None, "date", "date-time", "time", "uuid"}
    ):
        raise Rejected("rule", "no sensitive or unsupported input schemas")
    combinators = schema.keys() & {"$ref", "anyOf", "oneOf", "allOf"}
    if combinators:
        if len(combinators) != 1 or schema.keys() & {
            "properties",
            "items",
            "additionalProperties",
        }:
            raise Rejected("rule", "unambiguous input schemas required")
        key = next(iter(combinators))
        if key == "$ref":
            match = re.fullmatch(
                r"#/(definitions|\$defs)/([A-Za-z0-9_.-]+)", schema[key]
            )
            if not match:
                raise Rejected("rule", "only local input schemas supported")
            options = [root[match[1]][match[2]]]
        else:
            options = schema[key]
        if not isinstance(options, list) or not 1 <= len(options) <= 4:
            raise Rejected("rule", "unambiguous input schemas required")
        for option in options:
            _check_parameters(value, option, root, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", key) or re.search(
                r"secret|password|token|credential|(?:api|private|access)[_-]?key|authorization",
                key,
                re.IGNORECASE,
            ):
                raise Rejected("rule", "no sensitive or dynamic run inputs")
            child = schema.get("properties", {}).get(
                key, schema.get("additionalProperties")
            )
            _check_parameters(item, child, root, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_parameters(item, schema.get("items", {}), root, depth + 1)
    elif type(value) in (int, float):
        if not -(2**63) <= Decimal(str(value)) < 2**64:
            raise Rejected("rule", "parameter number outside the supported range")
    elif isinstance(value, str) and not _SHORT_LITERAL.fullmatch(value):
        raise Rejected("rule", "short literal text inputs only")


async def _copied_inputs(
    client: httpx.AsyncClient,
    deployment_id: UUID,
    version: UUID | None,
    source_id: UUID,
    overrides: dict[str, Any],
) -> dict[str, Any]:
    response = await client.get(f"flow_runs/{source_id}")
    if response.status_code == 403:
        raise Rejected("permission", "see_flows")
    source = response.raise_for_status().json()
    if source["id"] != str(source_id) or source.get("deployment_id") != str(
        deployment_id
    ):
        raise Rejected("rule", "copy only from this deployment")
    copied = {k: v for k, v in source["parameters"].items() if k not in overrides}
    # A past version could have marked a field sensitive even if today's
    # deployment no longer does. Require both schemas before showing it.
    if copied and source.get("deployment_version_id") != str(version):
        if not source.get("deployment_version_id"):
            raise Rejected("rule", "verified source deployment version required")
        source_version = UUID(source["deployment_version_id"])
        response = await client.get(
            f"deployments/{deployment_id}/versions/{source_version}"
        )
        previous = response.raise_for_status().json()
        if previous["id"] != str(source_version) or previous["deployment_id"] != str(
            deployment_id
        ):
            raise Rejected("rule", "verified source deployment version required")
        schema = previous["parameter_openapi_schema"]
        _check_parameters(copied, schema, schema)
    return copied


async def preview(
    client: httpx.AsyncClient,
    deployment_id: UUID,
    source_id: UUID | None,
    overrides: dict[str, Any],
) -> Preview:
    response = await client.get(f"deployments/{deployment_id}")
    if response.status_code == 403:
        raise Rejected("permission", "see_deployments")
    deployment = response.raise_for_status().json()
    if UUID(deployment["id"]) != deployment_id or deployment.get("disabled"):
        raise Rejected("rule", "an enabled deployment in this workspace")
    name = confirmation_label(deployment.get("name"))
    updated = deployment["updated"]
    if (
        not re.fullmatch(r"[0-9T:.+Z-]+", updated)
        or datetime.fromisoformat(updated.replace("Z", "+00:00")).tzinfo is None
    ):
        raise Rejected("rule", "a deployment revision timestamp is required")
    version = (
        UUID(deployment["version_id"]) if deployment["version_id"] is not None else None
    )
    parameters = dict(deployment["parameters"])
    if source_id is not None:
        parameters.update(
            await _copied_inputs(client, deployment_id, version, source_id, overrides)
        )
    parameters.update(overrides)
    data = json.dumps(parameters, sort_keys=True, allow_nan=False)
    if len(data) > 2048:
        raise Rejected("rule", "inputs must fit in the confirmation form")
    schema = deployment.get("parameter_openapi_schema") or {}
    if parameters:
        _check_parameters(json.loads(data), schema, schema)
    return Preview(
        deployment_id,
        name,
        UUID(deployment["flow_id"]),
        version,
        updated,
        data,
    )


def _validation_reason(response: httpx.Response, plan: Preview) -> str:
    # Raw validation diagnostics can echo the offending value. Reconstruct
    # only common messages for field names already visible in this preview.
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str):
        match = re.fullmatch(
            r"Error creating flow run: Validation failed for field '([A-Za-z0-9_-]+)'\. "
            r"Failure reason: .* is not of type '(integer|number|array|boolean|string|object)'",
            detail,
        )
        if match and match[1] in json.loads(plan.parameters):
            return f"parameter validation requires {match[1]} to have type {match[2]}"
    if response.status_code == 409:
        return "deployment changed, disabled or rejected during validation"
    return "deployment parameter validation or configuration"


def _comparable_inputs(data: str) -> object:
    """Compare JSON numbers by value while keeping booleans distinct.

    Storage can return 1e18 as 1000000000000000000. Tuples never occur
    in decoded JSON, so a wrapped number cannot equal a boolean or array.
    """

    def number(text: str) -> tuple[Decimal]:
        return (Decimal(text),)

    return json.loads(data, parse_int=number, parse_float=number)


async def start(
    client: httpx.AsyncClient,
    grant: Grant,
    plan: Preview,
    operation: UUID,
) -> WriteResult:
    # Reconnecting issues a new grant. Check it on every attempt, but keep the
    # same operation key across grants so a lost response cannot duplicate a run.
    if grant.expires <= time.time():
        raise Rejected("permission", "current individual Cloud session")
    identity = (
        f"deployment-run:{grant.actor}:{grant.account}:"
        f"{grant.workspace}:{plan.deployment_id}:{operation}"
    )
    key = hashlib.sha256(identity.encode()).hexdigest()
    version_id = str(plan.version) if plan.version is not None else None
    # Older servers may ignore extra fields on the ordinary launch route.
    # Only send the confirmed inputs to a route that requires the revision.
    response = await client.post(
        f"deployments/{plan.deployment_id}/create_flow_run_if_unchanged",
        json={
            "parameters": json.loads(plan.parameters),
            "idempotency_key": key,
            "expected_deployment": {"updated": plan.updated, "version_id": version_id},
        },
    )
    if response.status_code == 403:
        raise Rejected("permission", "run_deployments")
    if response.status_code in {404, 405}:
        raise Rejected("rule", "support for running this exact deployment revision")
    if response.status_code in {400, 409, 422}:
        raise Rejected("rule", _validation_reason(response, plan))
    # Only a replay (200) or a created run (201) can confirm this operation.
    if response.status_code not in {200, 201}:
        raise ValueError("Unknown deployment run outcome")
    run = response.json()
    run_id = UUID(run["id"])
    if (
        not run_id.int
        or run.get("deployment_id") != str(plan.deployment_id)
        or run["deployment_version_id"] != version_id
        or run.get("flow_id") != str(plan.flow_id)
        or run.get("idempotency_key") != key
        or _comparable_inputs(json.dumps(run.get("parameters"), allow_nan=False))
        != _comparable_inputs(plan.parameters)
    ):
        raise ValueError("Unconfirmed deployment run")
    return WriteResult(
        object_id=run_id,
        state={
            "type": StateType(run["state_type"]).value,
            "deployment_id": str(plan.deployment_id),
        },
        ui_url=HttpUrl(
            f"https://app.prefect.cloud/account/{grant.account}/workspace/{grant.workspace}/runs/flow-run/{run_id}"
        ),
    )
