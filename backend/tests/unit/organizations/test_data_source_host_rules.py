import pytest
from app.modules.organizations.data_source_policy import host_rejection


@pytest.mark.parametrize(
    "host",
    [
        "127.1",  # shorthand loopback
        "2130706433",  # decimal 127.0.0.1
        "0x7f000001",  # hexadecimal 127.0.0.1
        "0177.0.0.1",  # octal first byte
        "0x7f.1",
        "[::1]",  # bracketed IPv6
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "demo_business_acme,postgres",  # libpq multi-host list
        "/var/run/postgresql",  # unix socket directory
        "169.254.169.254",  # cloud metadata
        "LOCALHOST",
        "db.localhost",
        "metadata.google.internal",
        "ip6-localhost",  # in a container's default /etc/hosts
        "localhost.localdomain",
    ],
)
def test_host_forms_that_reach_the_platform_are_refused(host):
    assert host_rejection(host, blocked_hosts=["postgres"]) is not None


@pytest.mark.parametrize(
    "host",
    ["demo_business_acme", "db.example.com", "10.0.0.5", "172.18.0.4", "8.8.8.8"],
)
def test_ordinary_hosts_still_pass(host):
    assert host_rejection(host, blocked_hosts=["postgres"]) is None
