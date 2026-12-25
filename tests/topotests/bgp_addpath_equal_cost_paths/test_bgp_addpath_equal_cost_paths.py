#!/usr/bin/env python
# SPDX-License-Identifier: ISC

"""r1, r2 and r3 originate the same prefix. r4 reflects it to r5."""

import json
import os
import shlex
import sys

import pytest

sys.path.append(os.path.join(os.path.dirname(os.path.realpath(__file__)), "../"))

from lib import topotest
from lib.topogen import Topogen, get_topogen

pytestmark = [pytest.mark.bgpd, pytest.mark.staticd]

SHOW = "show bgp ipv4 unicast 203.0.113.0/24 json"
EQUAL_COST = "neighbor 198.51.100.5 addpath-tx-equal-cost-paths"
FIRST = {"nexthops": [{"ip": "192.0.2.1"}], "valid": True}
SECOND = {"nexthops": [{"ip": "192.0.2.2"}], "valid": True}
THIRD = {"nexthops": [{"ip": "192.0.2.3"}], "valid": True}


def setup_module(mod):
    tgen = Topogen({"s1": ("r1", "r2", "r3", "r4", "r5")}, mod.__name__)
    tgen.start_topology()
    for router in tgen.routers().values():
        router.load_frr_config()
    tgen.start_router()


def teardown_module(mod):
    get_topogen().stop_topology()


def show_json(router, command):
    return json.loads(router.vtysh_cmd(command, raises=True))


def check_paths(router, expected, alternative=None):
    """Compare exact path counts and distinct candidates, without ordering them."""
    paths = []

    def check():
        nonlocal paths
        output = show_json(router, SHOW)
        paths = output.get("paths")
        if not isinstance(paths, list) or len(paths) != len(expected):
            return {"expected": expected, "received": output}
        result = topotest.json_cmp({"paths": paths}, {"paths": expected})
        if result is not None and alternative is not None:
            result = topotest.json_cmp({"paths": paths}, {"paths": alternative})
        return result

    _, result = topotest.run_and_expect(check, None, count=130, wait=1)
    assert result is None, f"{router.name}: unexpected paths: {result}"
    return paths


@pytest.fixture
def routers():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)
    rr, client = tgen.gears["r4"], tgen.gears["r5"]

    def restore():
        running = rr.vtysh_cmd("show running-config", raises=True)
        maps = "\n".join(
            "no " + line.strip()
            for line in running.splitlines()
            if line.strip().startswith("neighbor 192.0.2.") and " route-map " in line
        )

        configure_af(tgen.gears["r3"], "network 203.0.113.0/24")
        set_cost(rr, 20)
        configure_af(client, "no neighbor 198.51.100.4 addpath-rx-paths-limit")
        # Recreate the output peer to clear strategy and outbound policy overrides.
        configure(
            rr,
            "router bgp 65000\n"
            "no neighbor 198.51.100.5\n"
            "no bgp deterministic-med\n"
            "neighbor 198.51.100.5 remote-as internal\n"
            "neighbor 198.51.100.5 timers connect 1\n"
            "address-family ipv4 unicast\n"
            "maximum-paths ibgp 1\n"
            "neighbor 198.51.100.5 route-reflector-client\n"
            f"{maps}",
        )
        check_paths(rr, rr_paths(20))
        check_paths(client, [FIRST])

    try:
        restore()
        yield rr, client
    finally:
        restore()


def configure(router, command):
    commands = f"configure terminal\n{command}\nend".splitlines()
    output = router.cmd_raises(
        "vtysh " + " ".join(f"-c {shlex.quote(line)}" for line in commands)
    )
    assert not output.strip(), f"{router.name}: CLI diagnostics for {command}: {output}"


def configure_af(router, command):
    configure(router, f"router bgp 65000\naddress-family ipv4 unicast\n{command}")


def set_cost(rr, cost):
    configure(rr, f"ip route 192.0.2.3/32 198.51.100.3 metric {cost}")


def rr_paths(cost):
    """Expected paths on r4 when r1 wins and only r3's IGP cost varies."""
    return [
        {
            "nexthops": [{"ip": "192.0.2.1", "metric": 10}],
            "valid": True,
            "bestpath": {"overall": True},
        },
        {"nexthops": [{"ip": "192.0.2.2", "metric": 10}], "valid": True},
        {"nexthops": [{"ip": "192.0.2.3", "metric": cost}], "valid": True},
    ]


def path_ids(router, field):
    paths = show_json(router, SHOW)["paths"]
    ids = {path["nexthops"][0]["ip"]: path[field] for path in paths}
    assert len(ids) == len(paths), f"{router.name}: duplicate nexthops: {paths}"
    assert all(ids.values()) and len(set(ids.values())) == len(ids), ids
    return ids


def peer_sessions(router):
    peers = show_json(router, "show bgp neighbor json")
    assert all(peer["bgpState"] == "Established" for peer in peers.values()), peers
    return {
        address: (peer["connectionsEstablished"], peer["connectionsDropped"])
        for address, peer in peers.items()
    }


@pytest.mark.parametrize("maxpaths", [1, 2])
def test_addpath_equal_cost_paths(routers, maxpaths):
    rr, client = routers
    initial = rr_paths(20)

    # Advertisements must be independent of the local multipath limit.
    configure_af(rr, f"maximum-paths ibgp {maxpaths}")
    check_paths(rr, initial)
    check_paths(client, [FIRST])

    # Enable the strategy after bestpath selection to exercise ID backfill.
    configure_af(rr, EQUAL_COST)
    assert EQUAL_COST in rr.vtysh_cmd("show running-config")
    check_paths(client, [FIRST, SECOND])
    check_paths(rr, initial)
    ids = path_ids(rr, "addpathTxIdEqualCostPaths")
    sessions = peer_sessions(rr)

    def check_state(expected):
        check_paths(client, expected)
        assert path_ids(rr, "addpathTxIdEqualCostPaths") == ids
        assert path_ids(client, "addpathRxId") == {
            path["nexthops"][0]["ip"]: ids[path["nexthops"][0]["ip"]]
            for path in expected
        }
        assert peer_sessions(rr) == sessions, "Attribute/cost change reset a session"

    check_state([FIRST, SECOND])

    # MED breaks the tie before IGP cost. The best path stays unchanged.
    configure_af(rr, "neighbor 192.0.2.2 route-map HIGH-MED in")
    check_state([FIRST])
    configure_af(rr, "no neighbor 192.0.2.2 route-map HIGH-MED in")
    check_state([FIRST, SECOND])

    # Change only the cost of reaching r3. Both previous paths must be withdrawn.
    set_cost(rr, 5)
    check_state([THIRD])

    # Local preference takes precedence over the lower IGP cost.
    configure_af(rr, "neighbor 192.0.2.3 route-map LOW in")
    check_state([FIRST, SECOND])
    configure_af(rr, "no neighbor 192.0.2.3 route-map LOW in")
    check_state([THIRD])

    # The third path joins and leaves a tie without a session reset.
    set_cost(rr, 10)
    check_state([FIRST, SECOND, THIRD])
    set_cost(rr, 20)
    check_state([FIRST, SECOND])
    check_paths(rr, initial)

    configure_af(rr, "no " + EQUAL_COST)
    assert EQUAL_COST not in rr.vtysh_cmd("show running-config")
    check_paths(client, [FIRST])


def test_equal_cost_respects_deterministic_med(routers):
    """Toggle deterministic MED while the neighbor keeps the same strategy."""
    rr, client = routers
    first = {**FIRST, "aspath": {"string": "65101"}}
    second = {**SECOND, "aspath": {"string": "65102"}}
    third = {**THIRD, "aspath": {"string": "65102"}, "metric": 10}

    def configure_bgp(command):
        configure(rr, f"router bgp 65000\n{command}")

    def deterministic_med():
        status = show_json(rr, "show bgp bestpath json")
        return status["default"]["bestPath"]["deterministicMed"]

    configure_bgp(
        "no bgp deterministic-med\n"
        "address-family ipv4 unicast\n"
        "neighbor 192.0.2.1 route-map FROM-AS1 in\n"
        "neighbor 192.0.2.2 route-map FROM-AS2-HIGH in\n"
        "neighbor 192.0.2.3 route-map FROM-AS2-LOW in\n"
        f"{EQUAL_COST}"
    )
    assert deterministic_med() is False
    check_paths(
        rr,
        [
            {**first, "bestpath": {"overall": True}},
            {**second, "metric": 100},
            third,
        ],
    )
    # r2 ties r1 across ASes. r3 has a higher IGP cost.
    check_paths(client, [first, second])

    # Within AS 65102, r2 loses to r3 on MED before IGP cost is compared.
    configure_bgp("bgp deterministic-med")
    assert deterministic_med() is True
    check_paths(client, [first])

    # A tie within AS 65102 must include both paths, even though only one
    # of them is marked as that group's winner.
    set_cost(rr, 10)
    check_paths(client, [first, third])
    configure_af(rr, "neighbor 192.0.2.2 route-map FROM-AS2-LOW in")
    check_paths(client, [first, {**second, "metric": 10}, third])
    configure_af(rr, "neighbor 192.0.2.2 route-map FROM-AS2-HIGH in")
    check_paths(client, [first, third])
    set_cost(rr, 20)
    check_paths(client, [first])

    configure_bgp("no bgp deterministic-med")
    assert deterministic_med() is False
    check_paths(client, [first, second])


def test_shorter_as_path_and_withdrawal(routers):
    """A shorter AS_PATH beats two tied paths with lower IGP cost."""
    rr, client = routers
    origin = get_topogen().gears["r3"]
    network = "network 203.0.113.0/24"
    first = {**FIRST, "aspath": {"string": "65101"}}
    second = {**SECOND, "aspath": {"string": "65101"}}
    configure_af(
        rr,
        "neighbor 192.0.2.1 route-map FROM-AS1 in\n"
        "neighbor 192.0.2.2 route-map FROM-AS1 in\n"
        f"{EQUAL_COST}",
    )
    check_paths(rr, [first, second, {**THIRD, "bestpath": {"overall": True}}])
    check_paths(client, [THIRD])

    configure_af(origin, "no " + network)
    check_paths(client, [first, second])
    configure_af(origin, network)
    check_paths(client, [THIRD])


def test_paths_limit_and_outbound_filter(routers):
    """Only advertised equal-cost paths count towards the receiver's limit."""
    rr, client = routers
    policy = "neighbor 198.51.100.5 route-map SKIP-R1 out"
    set_cost(rr, 10)
    # Negotiate the limit when enabling Add-Path resets the session.
    configure_af(client, "neighbor 198.51.100.4 addpath-rx-paths-limit 2")
    configure_af(rr, EQUAL_COST)
    check_paths(rr, rr_paths(10))

    def check_limit():
        peer = show_json(rr, "show bgp neighbor 198.51.100.5 json")
        expected = {
            "198.51.100.5": {
                "bgpState": "Established",
                "neighborCapabilities": {
                    "pathsLimit": {
                        "ipv4Unicast": {
                            "advertisedAndReceived": True,
                            "receivedPathsLimit": 2,
                        }
                    }
                },
            }
        }
        return topotest.json_cmp(peer, expected)

    _, result = topotest.run_and_expect(check_limit, None, count=130, wait=1)
    assert result is None, f"Paths-Limit was not negotiated: {result}"
    received = check_paths(client, [FIRST, SECOND], alternative=[FIRST, THIRD])

    # Filter the actual second slot, so even an arbitrary candidate order must
    # exercise refill rather than filtering a path outside the limit.
    nonbest = next(
        path["nexthops"][0]["ip"]
        for path in received
        if path["nexthops"][0]["ip"] != "192.0.2.1"
    )
    filtered = "SKIP-R2" if nonbest == "192.0.2.2" else "SKIP-R3"
    remaining = THIRD if nonbest == "192.0.2.2" else SECOND
    nonbest_policy = f"neighbor 198.51.100.5 route-map {filtered} out"
    configure_af(rr, nonbest_policy)
    check_paths(client, [FIRST, remaining])
    configure_af(rr, "no " + nonbest_policy)
    check_paths(client, [FIRST, SECOND], alternative=[FIRST, THIRD])

    # Filtering the best path leaves room for both remaining paths.
    configure_af(rr, policy)
    check_paths(client, [SECOND, THIRD])

    # A free slot must not be filled by a path with a higher IGP cost.
    set_cost(rr, 20)
    check_paths(rr, rr_paths(20))
    check_paths(client, [SECOND])
    configure_af(rr, "no " + policy)
    check_paths(client, [FIRST, SECOND])
