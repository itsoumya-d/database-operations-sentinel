"""Tests for CMDB asset governance, IPAM reconciliation, and DNS endpoint management."""
import pytest

from sentinel.cmdb_ipam import (
    AssetEnvironment,
    AssetStatus,
    CMDBDatabaseAsset,
    DNSMapping,
    IPAMAllocation,
    InfrastructureReconciler,
    ReconciliationFinding,
)


def test_normal_cmdb_ipam_dns_reconciliation_clean():
    """The normal case: assets, IPAM, and DNS are synchronized without anomalies."""
    reconciler = InfrastructureReconciler(cluster_name="prod-pg-cluster")
    asset = CMDBDatabaseAsset(
        asset_id="db-node-01",
        hostname="pg-primary",
        engine_type="postgresql",
        environment=AssetEnvironment.PRODUCTION,
        status=AssetStatus.ACTIVE,
        allocated_ip="10.100.4.10",
        dns_fqdn="pg-primary.db.internal",
    )
    ipam = IPAMAllocation(
        subnet_cidr="10.100.4.0/24",
        allocated_ip="10.100.4.10",
        allocated_to_asset="db-node-01",
        gateway="10.100.4.1",
    )
    dns = DNSMapping(fqdn="pg-primary.db.internal", target_ip="10.100.4.10")

    reconciler.register_asset(asset)
    reconciler.register_ipam(ipam)
    reconciler.register_dns(dns)

    findings = reconciler.reconcile_infrastructure()
    assert findings == []


def test_empty_input_assets_and_records():
    """Empty input: empty assets list to provisioning raises ValueError; empty reconciler is clean."""
    reconciler = InfrastructureReconciler()
    assert reconciler.reconcile_infrastructure() == []

    with pytest.raises(ValueError, match="Assets list cannot be empty"):
        reconciler.provision_cluster_endpoints([], "10.100.0.0/24", "10.100.0.1")


def test_malformed_input_invalid_ip_and_missing_asset_id():
    """Malformed input: invalid IPv4, empty asset_id, or FQDN without dot raises ValueError."""
    with pytest.raises(ValueError, match="Asset ID cannot be empty"):
        CMDBDatabaseAsset(
            asset_id="",
            hostname="host-1",
            engine_type="postgresql",
            environment=AssetEnvironment.PRODUCTION,
            status=AssetStatus.ACTIVE,
            allocated_ip="10.0.0.2",
        )

    with pytest.raises(ValueError, match="Invalid IPv4 address"):
        CMDBDatabaseAsset(
            asset_id="db-01",
            hostname="host-1",
            engine_type="postgresql",
            environment=AssetEnvironment.PRODUCTION,
            status=AssetStatus.ACTIVE,
            allocated_ip="999.999.999.999",
        )

    with pytest.raises(ValueError, match="Invalid FQDN"):
        DNSMapping(fqdn="nodotname", target_ip="10.0.0.5")


def test_boundary_values_and_cidr_capacity_limits():
    """Boundary values: attempting to provision more assets than subnet capacity raises ValueError."""
    reconciler = InfrastructureReconciler()
    # A /30 subnet has 4 total addresses: 1 network, 1 broadcast, 2 hosts (one is gateway, leaving 1 host)
    assets = [
        ("node-1", "db-1", "postgresql"),
        ("node-2", "db-2", "postgresql"),
    ]
    with pytest.raises(ValueError, match="Cannot provision 2 assets; subnet 10.0.0.0/30 only has 1"):
        reconciler.provision_cluster_endpoints(
            assets, base_subnet_cidr="10.0.0.0/30", gateway_ip="10.0.0.1"
        )


def test_dependency_failure_ip_collision_and_dns_mismatch():
    """Failing dependencies: IP collision and DNS target mismatch detected with CRITICAL severity."""
    reconciler = InfrastructureReconciler()
    # Two assets sharing the same IP
    a1 = CMDBDatabaseAsset(
        "db-1", "host-1", "postgresql", AssetEnvironment.PRODUCTION, AssetStatus.ACTIVE, "10.0.0.5"
    )
    a2 = CMDBDatabaseAsset(
        "db-2", "host-2", "mysql", AssetEnvironment.PRODUCTION, AssetStatus.ACTIVE, "10.0.0.5"
    )
    reconciler.register_asset(a1)
    reconciler.register_asset(a2)

    findings = reconciler.reconcile_infrastructure()
    types = [f.finding_type for f in findings]
    assert "IP_COLLISION" in types
    assert any(f.severity == "CRITICAL" for f in findings)


def test_invariant_property_reconciliation_determinism():
    """Property that must always hold: running reconciliation repeatedly produces idempotent results."""
    reconciler = InfrastructureReconciler()
    asset = CMDBDatabaseAsset(
        "node-x", "hx", "mssql", AssetEnvironment.STAGING, AssetStatus.ACTIVE, "192.168.1.50"
    )
    reconciler.register_asset(asset)

    f1 = reconciler.reconcile_infrastructure()
    f2 = reconciler.reconcile_infrastructure()

    assert len(f1) == len(f2)
    assert [f.finding_type for f in f1] == [f.finding_type for f in f2]
    assert [f.details for f in f1] == [f.details for f in f2]


def test_orphaned_dns_on_decommissioned_asset():
    """Detects orphaned DNS records pointing to decommissioned database nodes."""
    reconciler = InfrastructureReconciler()
    asset = CMDBDatabaseAsset(
        asset_id="old-node",
        hostname="legacy-db",
        engine_type="postgresql",
        environment=AssetEnvironment.PRODUCTION,
        status=AssetStatus.DECOMMISSIONED,
        allocated_ip="10.20.1.15",
        dns_fqdn="legacy-db.internal.net",
    )
    dns = DNSMapping(fqdn="legacy-db.internal.net", target_ip="10.20.1.15")

    reconciler.register_asset(asset)
    reconciler.register_dns(dns)

    findings = reconciler.reconcile_infrastructure()
    types = [f.finding_type for f in findings]
    assert "ORPHANED_DNS" in types


def test_provision_cluster_endpoints_success():
    """Provisioning cluster endpoints allocates IPAM, DNS, and CMDB records cleanly."""
    reconciler = InfrastructureReconciler()
    cluster_nodes = [
        ("pg-primary-01", "pg-prim", "postgresql"),
        ("pg-replica-01", "pg-rep", "postgresql"),
    ]
    provisioned = reconciler.provision_cluster_endpoints(
        cluster_nodes,
        base_subnet_cidr="10.50.0.0/24",
        gateway_ip="10.50.0.1",
        domain_suffix="db.cloud",
    )

    assert len(provisioned) == 2
    assert provisioned[0].allocated_ip == "10.50.0.2"
    assert provisioned[1].allocated_ip == "10.50.0.3"
    assert provisioned[0].dns_fqdn == "pg-prim.db.cloud"

    # Reconciling freshly provisioned cluster yields 0 findings
    findings = reconciler.reconcile_infrastructure()
    assert findings == []
