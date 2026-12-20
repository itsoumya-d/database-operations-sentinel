"""Tests for multi-tenant external organization & scope isolation gate."""

from __future__ import annotations

import pytest

from sentinel.tenant_scope_gate import (
    PrincipalIdentity,
    ResourceRequest,
    RolePolicy,
    TenantScopeError,
    evaluate_tenant_access,
    evaluate_tenant_scope_suite,
)

_DEFAULT_POLICIES = {
    "vendor_operator": RolePolicy(role="vendor_operator", allowed_scopes=("intake:write", "batch:read")),
    "customer_viewer": RolePolicy(role="customer_viewer", allowed_scopes=("delivery:read", "report:read")),
}


class _FailingDirectoryProbe:
    def resolve_org_membership(self, user_id: str, org_id: str) -> bool:
        raise TimeoutError(f"directory lookup timed out for {user_id}@{org_id}")


class _RevokingDirectoryProbe:
    def resolve_org_membership(self, user_id: str, org_id: str) -> bool:
        return False


def test_denials_refuse_cross_org_unverified_sso_and_missing_scope() -> None:
    cross_org_principal = PrincipalIdentity(
        user_id="usr-vendor-1",
        org_id="org-alpha",
        role="vendor_operator",
        scopes=("intake:write", "batch:read"),
        sso_verified=True,
        secret_token="tok_live_supersecret_999",
    )
    cross_org_req = ResourceRequest(
        org_id="org-beta",
        resource_type="intake_batch",
        resource_id="batch-42",
        required_scope="intake:write",
    )
    res_cross = evaluate_tenant_access(cross_org_principal, cross_org_req, _DEFAULT_POLICIES)
    assert res_cross.allowed is False
    assert res_cross.reason == "DENY_CROSS_ORG_ACCESS"
    assert "tok_live_supersecret_999" not in res_cross.redacted_principal_log

    unverified = PrincipalIdentity(
        user_id="usr-vendor-2",
        org_id="org-alpha",
        role="vendor_operator",
        scopes=("intake:write",),
        sso_verified=False,
        secret_token="tok_raw_secret_abc",
    )
    res_sso = evaluate_tenant_access(
        unverified,
        ResourceRequest("org-alpha", "intake_batch", "batch-1", "intake:write"),
        _DEFAULT_POLICIES,
    )
    assert res_sso.allowed is False
    assert res_sso.reason == "DENY_UNVERIFIED_SSO"
    assert "tok_raw_secret_abc" not in res_sso.redacted_principal_log

    escalated = evaluate_tenant_access(
        PrincipalIdentity("usr-cust-1", "org-gamma", "customer_viewer", ("delivery:read",), True),
        ResourceRequest("org-gamma", "admin_console", "cfg-1", "admin:write"),
        _DEFAULT_POLICIES,
    )
    assert escalated.allowed is False
    assert escalated.reason == "DENY_SCOPE_NOT_PERMITTED"


def test_normal_case_grants_scoped_same_org_sso_verified_principal() -> None:
    principal = PrincipalIdentity(
        user_id="usr-vendor-ok",
        org_id="org-alpha",
        role="vendor_operator",
        scopes=("intake:write", "batch:read"),
        sso_verified=True,
        secret_token="secret_token_should_redact",
    )
    req = ResourceRequest(
        org_id="org-alpha",
        resource_type="intake_batch",
        resource_id="batch-77",
        required_scope="intake:write",
    )
    decision = evaluate_tenant_access(principal, req, _DEFAULT_POLICIES)
    assert decision.allowed is True
    assert decision.reason == "ALLOW_SCOPED_TENANT_ACCESS"
    assert decision.org_id == "org-alpha"
    assert "secret_token_should_redact" not in decision.redacted_principal_log
    assert "***REDACTED***" in decision.redacted_principal_log


def test_empty_input_rejects_blank_org_user_or_policy_map() -> None:
    bad_user = PrincipalIdentity(user_id="", org_id="org-alpha", role="vendor_operator", scopes=("intake:write",), sso_verified=True)
    req = ResourceRequest(org_id="org-alpha", resource_type="batch", resource_id="b1", required_scope="intake:write")
    with pytest.raises(TenantScopeError, match="user_id"):
        evaluate_tenant_access(bad_user, req, _DEFAULT_POLICIES)

    good_user = PrincipalIdentity("u1", "org-alpha", "vendor_operator", ("intake:write",), True)
    with pytest.raises(TenantScopeError, match="policies"):
        evaluate_tenant_access(good_user, req, {})


def test_malformed_input_rejects_invalid_types_or_wildcard_scope_requests() -> None:
    good_user = PrincipalIdentity("u1", "org-alpha", "vendor_operator", ("*",), True)
    bad_req = ResourceRequest(org_id="org-alpha", resource_type="batch", resource_id="b1", required_scope="*")
    res = evaluate_tenant_access(good_user, bad_req, _DEFAULT_POLICIES)
    assert res.allowed is False
    assert res.reason == "DENY_WILDCARD_SCOPE_FORBIDDEN"

    with pytest.raises(TenantScopeError, match="ResourceRequest"):
        evaluate_tenant_access(good_user, None, _DEFAULT_POLICIES)  # type: ignore[arg-type]


def test_boundary_value_single_exact_scope_grant_and_revoked_membership() -> None:
    minimal_user = PrincipalIdentity("u1", "org-a", "vendor_operator", ("batch:read",), True)
    exact_req = ResourceRequest("org-a", "intake_batch", "b-0", "batch:read")
    assert evaluate_tenant_access(minimal_user, exact_req, _DEFAULT_POLICIES).allowed is True

    revoked = evaluate_tenant_access(minimal_user, exact_req, _DEFAULT_POLICIES, directory_probe=_RevokingDirectoryProbe())
    assert revoked.allowed is False
    assert revoked.reason == "DENY_ORG_MEMBERSHIP_REVOKED"


def test_dependency_failure_raises_clear_error_without_secret_leak() -> None:
    principal = PrincipalIdentity(
        user_id="usr-1",
        org_id="org-alpha",
        role="vendor_operator",
        scopes=("intake:write",),
        sso_verified=True,
        secret_token="top_secret_bearer_xyz",
    )
    req = ResourceRequest("org-alpha", "intake_batch", "b-9", "intake:write")
    with pytest.raises(TenantScopeError, match="directory membership probe failed") as exc_info:
        evaluate_tenant_access(principal, req, _DEFAULT_POLICIES, directory_probe=_FailingDirectoryProbe())
    assert "top_secret_bearer_xyz" not in str(exc_info.value)


def test_invariant_property_eval_suite_achieves_all_refusals_and_grants() -> None:
    summary = evaluate_tenant_scope_suite()
    assert summary.total_refusals == 6
    assert summary.baseline_refusals_caught == 0
    assert summary.guarded_refusals_caught == 6
    assert summary.total_grants == 2
    assert summary.guarded_grants_allowed == 2
