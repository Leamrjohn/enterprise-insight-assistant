"""Stop tenant data sources from borrowing platform secrets or reaching platform services.

Checked when a source is created and again right before every connection, so rows
saved before this rule existed are covered too. Name matching cannot catch DNS
aliases or container IPs; network isolation is the long-term fix.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable

from app.core.settings import Settings, get_settings


class DataSourcePolicyError(ValueError):
    """A data source points at something the platform must keep for itself."""


def platform_setting_names() -> frozenset[str]:
    return frozenset(name.upper() for name in Settings.model_fields)


def credential_rejection(
    name: str, *, allowlist: Iterable[str], platform_names: frozenset[str]
) -> str | None:
    """Return why this credential name is refused, or None when it may be read."""
    normalized = name.upper()
    if normalized not in {item.upper() for item in allowlist}:
        return "credential is not on the data source allowlist"
    # Only company admins configure sources, so a platform secret stays refused even
    # when someone lists it by mistake; platform-owned credentials belong to A11b.
    if normalized in platform_names:
        return "credential is a platform setting"
    return None


# Names that always resolve to this machine or a cloud metadata service.
# ip6-* names come from a container's default /etc/hosts.
_LOCAL_NAMES = frozenset(
    {
        "localhost",
        "localhost6",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
    }
)


def _legacy_ipv4(text: str) -> ipaddress.IPv4Address | None:
    """Read inet_aton forms resolvers still accept: 127.1, 2130706433, 0x7f.1, 0177.0.0.1."""
    parts = text.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    values = []
    for part in parts:
        try:
            if part.lower().startswith("0x"):
                values.append(int(part, 16))
            elif len(part) > 1 and part.startswith("0"):
                values.append(int(part, 8))
            else:
                values.append(int(part, 10))
        except ValueError:
            return None
    *head, last = values
    if any(v > 255 for v in head) or last >= 256 ** (4 - len(head)):
        return None
    number = 0
    for v in head:
        number = number * 256 + v
    return ipaddress.IPv4Address(number * 256 ** (4 - len(head)) + last)


def host_rejection(host: str, *, blocked_hosts: Iterable[str]) -> str | None:
    normalized = host.strip().rstrip(".").lower()
    # libpq reads a comma as a host list and a leading slash as a socket directory.
    if not normalized or any(c in normalized for c in ",/[]%@"):
        return "host must be a single host name or address"
    if normalized in {item.lower() for item in blocked_hosts}:
        return "host is a platform service"
    if normalized in _LOCAL_NAMES or normalized.endswith(".localhost"):
        return "host is a local or metadata address"
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        address = _legacy_ipv4(normalized)
    if address is None:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address.is_loopback or address.is_link_local or address.is_unspecified:
        return "host is a local or metadata address"
    return None


def ensure_data_source_allowed(*, credential_env_var: str, host: str) -> None:
    settings = get_settings()
    reason = credential_rejection(
        credential_env_var,
        allowlist=settings.data_source_credential_env_allowlist,
        platform_names=platform_setting_names(),
    ) or host_rejection(host, blocked_hosts=settings.data_source_blocked_hosts)
    if reason is not None:
        raise DataSourcePolicyError(f"data source is not allowed: {reason}")
