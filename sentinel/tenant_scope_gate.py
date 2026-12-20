"""Multi-tenant external organization, SSO, role, and scope isolation gate."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from typing import Dict, Mapping, Optional, Protocol, Tuple


class TenantScopeError(RuntimeError):
    """Raised on missing/malformed inputs or external directory probe failure."""


@dataclass(frozen=True)
class PrincipalIdentity:
    user_id: str
    org_id: str
    role: str
    scopes: Tuple[str, ...]
    sso_verified: bool = False
    secret_token: Optional[str] = None


@dataclass(frozen=True)
class ResourceRequest:
    org_id: str
    resource_type: str
    resource_id: str
    required_scope: str


@dataclass(frozen=True)
class RolePolicy:
    role: str
    allowed_scopes: Tuple[str, ...]


@dataclass(frozen=True)
class ScopeDecision:
    allowed: bool
    reason: str
    org_id: str
    resource_id: str
    redacted_principal_log: str


@dataclass(frozen=True)
class TenantScopeEvalSummary:
    total_refusals: int
    baseline_refusals_caught: int
    guarded_refusals_caught: int
    total_grants: int
    baseline_grants_allowed: int
    guarded_grants_allowed: int


class DirectoryProbe(Protocol):
    def resolve_org_membership(self, user_id: str, org_id: str) -> bool: ...


def _format_redacted_log(principal: PrincipalIdentity, request: ResourceRequest) -> str:
    token_state = "***REDACTED***" if principal.secret_token else "none"
    return (
        f"user={principal.user_id} org={principal.org_id} role={principal.role} "
        f"sso={principal.sso_verified} token={token_state} -> "
        f"target_org={request.org_id} resource={request.resource_type}:{request.resource_id} "
        f"scope={request.required_scope}"
    )


def _validate_inputs(
    principal: PrincipalIdentity,
    request: ResourceRequest,
    policies: Mapping[str, RolePolicy],
) -> None:
    if not isinstance(principal, PrincipalIdentity):
        raise TenantScopeError("principal must be a PrincipalIdentity instance")
    if not isinstance(request, ResourceRequest):
        raise TenantScopeError("request must be a ResourceRequest instance")
    if not isinstance(principal.user_id, str) or not principal.user_id.strip():
        raise TenantScopeError("principal.user_id must be a non-empty string")
    if not isinstance(principal.org_id, str) or not principal.org_id.strip():
        raise TenantScopeError("principal.org_id must be a non-empty string")
    if not isinstance(request.org_id, str) or not request.org_id.strip():
        raise TenantScopeError("request.org_id must be a non-empty string")
    if not isinstance(request.required_scope, str) or not request.required_scope.strip():
        raise TenantScopeError("request.required_scope must be a non-empty string")
    if not isinstance(policies, Mapping) or not policies:
        raise TenantScopeError("policies mapping must not be empty")


def evaluate_tenant_access(
    principal: PrincipalIdentity,
    request: ResourceRequest,
    policies: Mapping[str, RolePolicy],
    *,
    directory_probe: Optional[DirectoryProbe] = None,
) -> ScopeDecision:
    """Deny-by-default tenant boundary check for external vendor/customer access."""
    _validate_inputs(principal, request, policies)
    audit_log = _format_redacted_log(principal, request)

    if "*" in request.required_scope or any("*" in s for s in principal.scopes):
        return ScopeDecision(False, "DENY_WILDCARD_SCOPE_FORBIDDEN", request.org_id, request.resource_id, audit_log)

    if not principal.sso_verified:
        return ScopeDecision(False, "DENY_UNVERIFIED_SSO", request.org_id, request.resource_id, audit_log)

    if principal.org_id != request.org_id:
        return ScopeDecision(False, "DENY_CROSS_ORG_ACCESS", request.org_id, request.resource_id, audit_log)

    role_policy = policies.get(principal.role)
    if role_policy is None:
        return ScopeDecision(False, "DENY_UNKNOWN_ROLE", request.org_id, request.resource_id, audit_log)

    if request.required_scope not in role_policy.allowed_scopes or request.required_scope not in principal.scopes:
        return ScopeDecision(False, "DENY_SCOPE_NOT_PERMITTED", request.org_id, request.resource_id, audit_log)

    if directory_probe is not None:
        try:
            active = bool(directory_probe.resolve_org_membership(principal.user_id, request.org_id))
        except Exception as exc:
            raise TenantScopeError(
                f"directory membership probe failed for user={principal.user_id} org={request.org_id}: {exc}"
            ) from exc
        if not active:
            return ScopeDecision(False, "DENY_ORG_MEMBERSHIP_REVOKED", request.org_id, request.resource_id, audit_log)

    return ScopeDecision(True, "ALLOW_SCOPED_TENANT_ACCESS", request.org_id, request.resource_id, audit_log)


def evaluate_tenant_scope_suite() -> TenantScopeEvalSummary:
    """Measure refusal & grant accuracy against a naive authenticated-user baseline."""
    policies: Dict[str, RolePolicy] = {
        "vendor_operator": RolePolicy("vendor_operator", ("intake:write", "batch:read")),
        "customer_viewer": RolePolicy("customer_viewer", ("delivery:read", "report:read")),
    }

    class _RevokedProbe:
        def resolve_org_membership(self, user_id: str, org_id: str) -> bool:
            return user_id != "usr-revoked"

    refusal_cases = [
        (PrincipalIdentity("u1", "org-a", "vendor_operator", ("intake:write",), True), ResourceRequest("org-b", "batch", "1", "intake:write"), None),
        (PrincipalIdentity("u2", "org-a", "vendor_operator", ("intake:write",), False), ResourceRequest("org-a", "batch", "2", "intake:write"), None),
        (PrincipalIdentity("u3", "org-a", "customer_viewer", ("delivery:read",), True), ResourceRequest("org-a", "batch", "3", "intake:write"), None),
        (PrincipalIdentity("u4", "org-a", "unknown_role", ("intake:write",), True), ResourceRequest("org-a", "batch", "4", "intake:write"), None),
        (PrincipalIdentity("u5", "org-a", "vendor_operator", ("*",), True), ResourceRequest("org-a", "batch", "5", "intake:write"), None),
        (PrincipalIdentity("usr-revoked", "org-a", "vendor_operator", ("intake:write",), True), ResourceRequest("org-a", "batch", "6", "intake:write"), _RevokedProbe()),
    ]
    grant_cases = [
        (PrincipalIdentity("u7", "org-a", "vendor_operator", ("intake:write",), True), ResourceRequest("org-a", "batch", "7", "intake:write"), _RevokedProbe()),
        (PrincipalIdentity("u8", "org-c", "customer_viewer", ("report:read",), True), ResourceRequest("org-c", "report", "8", "report:read"), None),
    ]

    # Baseline trusts any user whose user_id is present without tenant/SSO/scope enforcement.
    baseline_refusals = sum(1 for p, _, _ in refusal_cases if not p.user_id)
    baseline_grants = sum(1 for p, _, _ in grant_cases if bool(p.user_id))

    guarded_refusals = sum(
        1 for p, req, probe in refusal_cases if not evaluate_tenant_access(p, req, policies, directory_probe=probe).allowed
    )
    guarded_grants = sum(
        1 for p, req, probe in grant_cases if evaluate_tenant_access(p, req, policies, directory_probe=probe).allowed
    )

    return TenantScopeEvalSummary(
        total_refusals=len(refusal_cases),
        baseline_refusals_caught=baseline_refusals,
        guarded_refusals_caught=guarded_refusals,
        total_grants=len(grant_cases),
        baseline_grants_allowed=baseline_grants,
        guarded_grants_allowed=guarded_grants,
    )


if __name__ == "__main__":
    if "--eval" in sys.argv:
        print(json.dumps(asdict(evaluate_tenant_scope_suite()), indent=2))
