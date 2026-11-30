"""CMDB asset governance, IPAM reconciliation, and DNS endpoint management."""
from dataclasses import dataclass
from enum import Enum
import ipaddress
from typing import Dict, List, Optional, Set, Tuple


class AssetEnvironment(str, Enum):
    PRODUCTION = "production"
    STAGING = "staging"
    DEVELOPMENT = "development"
    DR = "dr"


class AssetStatus(str, Enum):
    PROVISIONED = "provisioned"
    ACTIVE = "active"
    DECOMMISSIONED = "decommissioned"
    DRIFT_DETECTED = "drift_detected"


@dataclass
class CMDBDatabaseAsset:
    asset_id: str
    hostname: str
    engine_type: str
    environment: AssetEnvironment
    status: AssetStatus
    allocated_ip: str
    dns_fqdn: Optional[str] = None
    owner_team: str = "database-infrastructure"

    def __post_init__(self) -> None:
        if not self.asset_id or not self.asset_id.strip():
            raise ValueError("Asset ID cannot be empty")
        if not self.hostname or not self.hostname.strip():
            raise ValueError("Hostname cannot be empty")
        try:
            ipaddress.IPv4Address(self.allocated_ip)
        except ValueError as err:
            raise ValueError(f"Invalid IPv4 address: {self.allocated_ip}") from err


@dataclass
class IPAMAllocation:
    subnet_cidr: str
    allocated_ip: str
    allocated_to_asset: str
    gateway: str
    is_reserved: bool = False

    def __post_init__(self) -> None:
        try:
            net = ipaddress.IPv4Network(self.subnet_cidr, strict=False)
            addr = ipaddress.IPv4Address(self.allocated_ip)
            gw = ipaddress.IPv4Address(self.gateway)
        except ValueError as err:
            raise ValueError(f"Invalid network or IP representation: {err}") from err

        if addr not in net:
            raise ValueError(f"Allocated IP {self.allocated_ip} outside subnet {self.subnet_cidr}")
        if gw not in net:
            raise ValueError(f"Gateway {self.gateway} outside subnet {self.subnet_cidr}")


@dataclass
class DNSMapping:
    fqdn: str
    target_ip: str
    record_type: str = "A"
    ttl_seconds: int = 300

    def __post_init__(self) -> None:
        if not self.fqdn or not self.fqdn.strip() or "." not in self.fqdn:
            raise ValueError(f"Invalid FQDN: {self.fqdn}")
        try:
            ipaddress.IPv4Address(self.target_ip)
        except ValueError as err:
            raise ValueError(f"Invalid DNS target IP: {self.target_ip}") from err
        if self.ttl_seconds <= 0:
            raise ValueError(f"TTL must be positive, got {self.ttl_seconds}")


@dataclass
class ReconciliationFinding:
    asset_id: str
    severity: str  # CRITICAL, WARNING, INFO
    finding_type: str  # IP_COLLISION, DNS_MISMATCH, UNTRACKED_IPAM, ORPHANED_DNS
    details: str


class InfrastructureReconciler:
    """Reconciles CMDB database asset records against IPAM allocations and DNS mappings."""

    def __init__(self, cluster_name: str = "primary-cluster") -> None:
        self.cluster_name = cluster_name
        self._assets: Dict[str, CMDBDatabaseAsset] = {}
        self._ipam: Dict[str, IPAMAllocation] = {}  # ip -> allocation
        self._dns: Dict[str, DNSMapping] = {}  # fqdn -> mapping

    def register_asset(self, asset: CMDBDatabaseAsset) -> None:
        self._assets[asset.asset_id] = asset

    def register_ipam(self, allocation: IPAMAllocation) -> None:
        self._ipam[allocation.allocated_ip] = allocation

    def register_dns(self, record: DNSMapping) -> None:
        self._dns[record.fqdn] = record

    def get_asset(self, asset_id: str) -> Optional[CMDBDatabaseAsset]:
        return self._assets.get(asset_id)

    def reconcile_infrastructure(self) -> List[ReconciliationFinding]:
        """Perform bi-directional reconciliation detecting collisions, drift, and orphaned records."""
        findings: List[ReconciliationFinding] = []

        # 1. Detect IP collisions across active CMDB assets
        ip_usage: Dict[str, List[str]] = {}
        for a_id, asset in self._assets.items():
            if asset.status != AssetStatus.DECOMMISSIONED:
                ip_usage.setdefault(asset.allocated_ip, []).append(a_id)

        for ip, asset_ids in ip_usage.items():
            if len(asset_ids) > 1:
                findings.append(
                    ReconciliationFinding(
                        asset_id=",".join(asset_ids),
                        severity="CRITICAL",
                        finding_type="IP_COLLISION",
                        details=f"Multiple active assets share IP {ip}: {asset_ids}",
                    )
                )

        # 2. Reconcile CMDB against IPAM
        for a_id, asset in self._assets.items():
            if asset.status == AssetStatus.DECOMMISSIONED:
                continue

            ipam_rec = self._ipam.get(asset.allocated_ip)
            if not ipam_rec:
                findings.append(
                    ReconciliationFinding(
                        asset_id=a_id,
                        severity="WARNING",
                        finding_type="UNTRACKED_IPAM",
                        details=f"Asset {a_id} uses IP {asset.allocated_ip} with no IPAM record",
                    )
                )
            elif ipam_rec.allocated_to_asset != a_id:
                findings.append(
                    ReconciliationFinding(
                        asset_id=a_id,
                        severity="CRITICAL",
                        finding_type="IPAM_OWNERSHIP_MISMATCH",
                        details=(
                            f"Asset {a_id} claims IP {asset.allocated_ip}, but IPAM is allocated "
                            f"to {ipam_rec.allocated_to_asset}"
                        ),
                    )
                )

            # 3. Reconcile DNS mapping
            if asset.dns_fqdn:
                dns_rec = self._dns.get(asset.dns_fqdn)
                if not dns_rec:
                    findings.append(
                        ReconciliationFinding(
                            asset_id=a_id,
                            severity="WARNING",
                            finding_type="MISSING_DNS_RECORD",
                            details=f"Asset {a_id} specifies FQDN {asset.dns_fqdn} with no DNS entry",
                        )
                    )
                elif dns_rec.target_ip != asset.allocated_ip:
                    findings.append(
                        ReconciliationFinding(
                            asset_id=a_id,
                            severity="CRITICAL",
                            finding_type="DNS_MISMATCH",
                            details=(
                                f"Asset {a_id} allocated IP {asset.allocated_ip} != DNS target "
                                f"{dns_rec.target_ip} for {asset.dns_fqdn}"
                            ),
                        )
                    )

        # 4. Detect orphaned DNS pointing to decommissioned assets
        for a_id, asset in self._assets.items():
            if asset.status == AssetStatus.DECOMMISSIONED and asset.dns_fqdn:
                if asset.dns_fqdn in self._dns:
                    findings.append(
                        ReconciliationFinding(
                            asset_id=a_id,
                            severity="CRITICAL",
                            finding_type="ORPHANED_DNS",
                            details=(
                                f"Decommissioned asset {a_id} still has active DNS mapping "
                                f"{asset.dns_fqdn} -> {self._dns[asset.dns_fqdn].target_ip}"
                            ),
                        )
                    )

        return findings

    def provision_cluster_endpoints(
        self,
        assets: List[Tuple[str, str, str]],  # (asset_id, hostname, engine_type)
        base_subnet_cidr: str,
        gateway_ip: str,
        domain_suffix: str = "db.internal",
    ) -> List[CMDBDatabaseAsset]:
        """Automatically allocate sequential IPAM addresses, DNS mappings, and CMDB assets."""
        if not assets:
            raise ValueError("Assets list cannot be empty for provisioning")
        network = ipaddress.IPv4Network(base_subnet_cidr, strict=False)
        hosts = [h for h in network.hosts() if str(h) != gateway_ip]

        if len(assets) > len(hosts):
            raise ValueError(
                f"Cannot provision {len(assets)} assets; subnet {base_subnet_cidr} only has "
                f"{len(hosts)} available host IPs"
            )

        provisioned: List[CMDBDatabaseAsset] = []
        for idx, (a_id, host, eng) in enumerate(assets):
            target_ip = str(hosts[idx])
            fqdn = f"{host}.{domain_suffix}"

            # Create and register IPAM allocation
            ipam = IPAMAllocation(
                subnet_cidr=base_subnet_cidr,
                allocated_ip=target_ip,
                allocated_to_asset=a_id,
                gateway=gateway_ip,
            )
            self.register_ipam(ipam)

            # Create and register DNS mapping
            dns = DNSMapping(fqdn=fqdn, target_ip=target_ip)
            self.register_dns(dns)

            # Create and register CMDB asset
            asset = CMDBDatabaseAsset(
                asset_id=a_id,
                hostname=host,
                engine_type=eng,
                environment=AssetEnvironment.PRODUCTION,
                status=AssetStatus.ACTIVE,
                allocated_ip=target_ip,
                dns_fqdn=fqdn,
            )
            self.register_asset(asset)
            provisioned.append(asset)

        return provisioned
