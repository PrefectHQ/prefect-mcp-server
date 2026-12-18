"""Cloud requests for starting a single deployment run."""

import hashlib
import json
import re
import time
from dataclasses import dataclass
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
_SCOPES = {"prefect-cloud:workspaces", "prefect-cloud:workspaces:write"}


class Rejected(Exception):
    """Only server-authored, safe reasons may cross this boundary."""

    def __init__(self, kind: Literal["rule", "permission"], reason: str):
        self.kind = kind
        self.reason = reason


@dataclass(frozen=True, repr=False)
class Grant:
    token: str
    actor: UUID
    session: UUID | None
    grant_id: UUID
    account: UUID
    workspace: UUID
    expires: int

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
    service = claims.get("grant_type") == "client_credentials"
    if (
        claims.get("iss") != _API
        or claims.get("aud") != _RESOURCE
        or not verified.expires_at
        or verified.expires_at <= time.time()
        or claims.get("exp") != verified.expires_at
        or (service and "session_id" in claims)
        or (not service and not claims.get("session_id"))
        or not claims.get("actor_id")
        or not claims.get("mcp_grant_id")
        or "service_account_id" in claims
    ):
        raise Rejected("permission", "current Cloud authorization")
    claimed_scopes = set(claims.get("scope", "").split())
    if set(verified.scopes) == claimed_scopes == {"prefect-cloud:workspaces"}:
        action = (
            "Request a new service account token with workspace write access."
            if service
            else "Reconnect to Prefect Cloud and allow workspace writes."
        )
        raise Rejected("permission", f"prefect-cloud:workspaces:write. {action}")
    if not _SCOPES.issubset(verified.scopes) or not _SCOPES.issubset(claimed_scopes):
        raise Rejected(
            "permission", "prefect-cloud:workspaces and prefect-cloud:workspaces:write"
        )
    ids = claims.get("mcp_workspace_ids")
    if not isinstance(ids, list) or str(workspace_id) not in ids:
        raise Rejected("permission", "workspace in token scope")
    actor = UUID(claims["actor_id"])
    session = None if service else UUID(claims["session_id"])
    grant_id = UUID(claims["mcp_grant_id"])
    if not actor.int or not grant_id.int or (session is not None and not session.int):
        raise Rejected("permission", "current Cloud authorization")
    workspaces = await cloud_oauth.list_authorized_workspaces(bearer)
    matches = [w for w in workspaces if w.workspace_id == workspace_id]
    if len(matches) != 1:
        raise Rejected("permission", "workspace in current OAuth grant")
    return Grant(
        bearer,
        actor,
        session,
        grant_id,
        matches[0].account_id,
        workspace_id,
        verified.expires_at,
    )


@dataclass(frozen=True, repr=False)
class PreparedRun:
    deployment_id: UUID
    flow_id: UUID
    parameters: str


_SENSITIVE = re.compile(
    r"secret|password|token|credential|(?:api|private|access)[ _-]?key|authorization",
    re.IGNORECASE,
)


def _check_parameters(value: Any, schema: dict[str, Any], root: dict[str, Any]) -> None:
    """Screen literals for private and dynamic inputs. Cloud validates the schema."""
    if (
        schema.get("writeOnly")
        or schema.get("sensitive")
        or schema.get("x-sensitive")
        or schema.get("secret")
        or _SENSITIVE.search(str(schema.get("format", "")))
        or schema.keys()
        & {
            "if",
            "then",
            "else",
            "patternProperties",
            "$dynamicRef",
            "prefixItems",
            "dependentSchemas",
        }
    ):
        raise Rejected("rule", "no sensitive or dynamic run inputs")
    if "$ref" in schema:
        match = re.fullmatch(r"#/(definitions|\$defs)/([^/]+)", schema["$ref"])
        if not match:
            raise Rejected("rule", "only local input schemas supported")
        _check_parameters(value, root[match[1]][match[2]], root)
    for keyword in ("anyOf", "oneOf", "allOf"):
        for option in schema.get(keyword, []):
            _check_parameters(value, option, root)
    if isinstance(value, dict):
        for key, item in value.items():
            if _SENSITIVE.search(key) or key in {
                "__prefect_kind",
                "$ref",
                "$schema",
                "$block_document_id",
            }:
                raise Rejected("rule", "no sensitive or dynamic run inputs")
            child = schema.get("properties", {}).get(
                key, schema.get("additionalProperties")
            )
            _check_parameters(item, child if isinstance(child, dict) else {}, root)
    elif isinstance(value, list):
        for item in value:
            _check_parameters(item, schema.get("items", {}), root)
    elif isinstance(value, str) and ("{{" in value or "{%" in value):
        raise Rejected("rule", "no dynamic run inputs")


def _check_copied_fields(copied: dict[str, Any], schema: dict[str, Any]) -> None:
    if any(not schema.get("properties", {}).get(key) for key in copied):
        raise Rejected("rule", "verified schema required for copied fields")


async def _copied_inputs(
    client: httpx.AsyncClient,
    deployment_id: UUID,
    version: str | None,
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
    # deployment no longer does. Require both schemas before copying it.
    if copied and (not version or source.get("deployment_version_id") != version):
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
        _check_copied_fields(copied, schema)
        _check_parameters(copied, schema, schema)
    return copied


async def prepare_run(
    client: httpx.AsyncClient,
    deployment_id: UUID,
    source_id: UUID | None,
    overrides: dict[str, Any],
) -> PreparedRun:
    response = await client.get(f"deployments/{deployment_id}")
    if response.status_code == 403:
        raise Rejected("permission", "see_deployments")
    deployment = response.raise_for_status().json()
    if UUID(deployment["id"]) != deployment_id or deployment.get("disabled"):
        raise Rejected("rule", "an enabled deployment in this workspace")
    schema = deployment.get("parameter_openapi_schema") or {}
    parameters = dict(deployment["parameters"])
    if source_id is not None:
        copied = await _copied_inputs(
            client,
            deployment_id,
            deployment.get("version_id"),
            source_id,
            overrides,
        )
        _check_copied_fields(copied, schema)
        parameters.update(copied)
    parameters.update(overrides)
    data = json.dumps(parameters, sort_keys=True, allow_nan=False)
    if parameters:
        _check_parameters(parameters, schema, schema)
    return PreparedRun(
        deployment_id,
        UUID(deployment["flow_id"]),
        data,
    )


def _validation_reason(response: httpx.Response, plan: PreparedRun) -> str:
    # Raw validation diagnostics can echo the offending value. Reconstruct
    # only common messages for field names present in the submitted inputs.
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
        return "deployment disabled or rejected during validation"
    return "deployment parameter validation or configuration"


async def start(
    client: httpx.AsyncClient,
    grant: Grant,
    plan: PreparedRun,
    operation: UUID,
) -> WriteResult:
    if grant.expires <= time.time():
        raise Rejected("permission", "current Cloud authorization")
    # A reconnect can change the grant for the same person and operation.
    identity = (
        f"deployment-run:{grant.actor}:{grant.account}:"
        f"{grant.workspace}:{plan.deployment_id}:{operation}"
    )
    key = hashlib.sha256(identity.encode()).hexdigest()
    response = await client.post(
        f"deployments/{plan.deployment_id}/create_flow_run",
        json={
            "parameters": json.loads(plan.parameters),
            "idempotency_key": key,
        },
    )
    if response.status_code == 403:
        raise Rejected("permission", "run_deployments")
    if response.status_code in {400, 409, 422}:
        raise Rejected("rule", _validation_reason(response, plan))
    run = response.raise_for_status().json()
    if (
        run.get("deployment_id") != str(plan.deployment_id)
        or run.get("flow_id") != str(plan.flow_id)
        or run.get("idempotency_key") != key
        # JSON distinguishes true and 1, unlike Python dictionary equality.
        or json.dumps(run.get("parameters"), sort_keys=True, allow_nan=False)
        != plan.parameters
    ):
        raise ValueError("Unconfirmed deployment run")
    run_id = UUID(run["id"])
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
