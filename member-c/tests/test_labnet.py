"""Static checks of the lab's compose file (labnet/compose.yaml), for the security rule.

They run without Docker. labnet/verify.sh checks the running lab.
"""

from pathlib import Path

import pytest
import yaml

COMPOSE = yaml.safe_load((Path(__file__).parent.parent / "labnet" / "compose.yaml").read_text())
SERVICES = COMPOSE["services"]


@pytest.mark.parametrize("name", sorted(COMPOSE["networks"]))
def test_every_network_is_internal(name):
    network = COMPOSE["networks"][name]
    assert network["internal"] is True
    # Our own subnets, so that verify.sh and the attack tools can check targets.
    assert network["ipam"]["config"][0]["subnet"].startswith("172.30.")


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_no_container_can_reach_the_host_network(name):
    service = SERVICES[name]
    assert "ports" not in service
    assert not service.get("privileged")
    assert service.get("pull_policy") == "never"
    mode = service.get("network_mode")
    if mode is None:
        assert set(service["networks"]) <= set(COMPOSE["networks"])
    else:
        # The only network_mode allowed is sharing the server's own namespace, which is on
        # the lab's internal networks only — never the host. Such a service declares no
        # networks of its own, and so cannot reach outside any more than the server can.
        assert mode == "service:server", name
        assert "networks" not in service


def test_the_probe_shares_the_server_but_not_its_cpus():
    # The measurement sidecar: it may see the server's packets and process, but it runs on
    # the lab CPUs so it never steals the server's (the point of moving it off the server).
    probe = SERVICES["server-probe"]
    assert probe["network_mode"] == "service:server"
    assert probe["pid"] == "service:server"
    assert probe["cpuset"] == "${LAB_CPUS:-2,3}"
    assert "networks" not in probe and "ports" not in probe


def test_the_attacker_has_only_raw_sockets():
    attacker = SERVICES["attacker"]
    assert attacker["cap_drop"] == ["ALL"]
    assert attacker["cap_add"] == ["NET_RAW"]


def test_server_settings_come_from_the_environment():
    sysctls = SERVICES["server"]["sysctls"]
    assert sysctls["net.core.somaxconn"] == "${SOMAXCONN:-4096}"
    assert sysctls["net.ipv4.tcp_max_syn_backlog"] == "${TCP_MAX_SYN_BACKLOG:-4096}"
    assert sysctls["net.ipv4.tcp_syncookies"] == "${TCP_SYNCOOKIES:-1}"
    assert "exam-data:/data" in SERVICES["server"]["volumes"]


def test_the_server_has_its_own_cpus():
    assert SERVICES["server"]["cpuset"] == "${SERVER_CPUS:-0,1}"
    for name, service in SERVICES.items():
        if name != "server":
            assert service["cpuset"] == "${LAB_CPUS:-2,3}", name


@pytest.mark.parametrize("router", ["nat-router", "hostel-router", "mobile-router"])
def test_link_rates_come_from_the_environment(router):
    group = router.split("-")[0].replace("nat", "lab").upper()
    assert SERVICES[router]["environment"]["RATE"].startswith(f"${{{group}_RATE:-")
