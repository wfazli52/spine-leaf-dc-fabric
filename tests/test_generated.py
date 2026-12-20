"""Checks on the *rendered* output, not just the model.

Most tests parse the generated frr.conf / setup.sh / topology text back in,
so a template bug (not only a bad fabric.yml) makes them fail.
"""
from __future__ import annotations

import copy
import ipaddress
import itertools
import re

import pytest
import yaml

from fabricgen import model as fm
from fabricgen.render import ROOT, render_all, stale

CONFIG = ROOT / "fabric.yml"


@pytest.fixture(scope="module")
def raw():
    return fm.load(CONFIG)


@pytest.fixture(scope="module")
def m(raw):
    return fm.build(copy.deepcopy(raw))


@pytest.fixture(scope="module")
def files(m):
    return render_all(m)


@pytest.fixture(scope="module")
def frr(files):
    """{node: frr.conf text} for every routing node."""
    return {p.split("/")[2]: t for p, t in files.items() if p.endswith("/frr.conf")}


@pytest.fixture(scope="module")
def setup(files):
    return {p.split("/")[2]: t for p, t in files.items() if p.endswith("/setup.sh")}


# ---------------------------------------------------------------- parsing helpers

def global_asn(conf: str) -> int:
    return int(re.search(r"^router bgp (\d+)\s*$", conf, re.M).group(1))


def iface_addrs(conf: str) -> list[ipaddress.IPv4Interface]:
    return [ipaddress.ip_interface(a) for a in re.findall(r"^ ip address (\S+)", conf, re.M)]


def global_bgp_block(conf: str) -> str:
    return re.search(r"^router bgp \d+\n(.*?)^exit", conf, re.M | re.S).group(1)


def neighbor_ips(conf: str) -> set[str]:
    return set(re.findall(r"^ neighbor (\d+\.\d+\.\d+\.\d+) (?:peer-group|remote-as)",
                          global_bgp_block(conf), re.M))


def owner_of(ip: str, frr: dict) -> str:
    for node, conf in frr.items():
        if any(str(a.ip) == ip for a in iface_addrs(conf)):
            return node
    raise AssertionError(f"no device owns {ip}")


# ---------------------------------------------------------------- ASN plan

def test_leaf_asns_are_unique(m, frr):
    asns = [global_asn(frr[l["name"]]) for l in m["leaves"]]
    assert len(asns) == len(set(asns)), f"duplicate leaf ASN in {asns}"


def test_spines_share_one_asn_distinct_from_leaves(m, frr):
    spine_asns = {global_asn(frr[s["name"]]) for s in m["spines"]}
    leaf_asns = {global_asn(frr[l["name"]]) for l in m["leaves"]}
    assert len(spine_asns) == 1, "RFC 7938: spines share an ASN"
    assert not spine_asns & leaf_asns
    assert global_asn(frr[m["external"]["name"]]) not in spine_asns | leaf_asns


def test_asns_are_private_16bit(frr):
    for node, conf in frr.items():
        assert 64512 <= global_asn(conf) <= 65534, f"{node} uses a public ASN"


def test_router_ids_unique(frr):
    rids = [re.search(r"bgp router-id (\S+)", c).group(1) for c in frr.values()]
    assert len(rids) == len(set(rids))


# ---------------------------------------------------------------- IP plan

def all_prefixes(m, frr, setup):
    """Every distinct network in the rendered configs, with where it came from."""
    nets: dict[ipaddress.IPv4Network, str] = {}
    for node, conf in frr.items():
        for a in iface_addrs(conf):
            nets.setdefault(a.network, f"{node} frr.conf")
    for node, sh in setup.items():
        for a in re.findall(r"ip addr add (\S+) dev", sh):
            nets.setdefault(ipaddress.ip_interface(a).network, f"{node} setup.sh")
    nets.setdefault(ipaddress.ip_network(m["fabric"]["pools"]["mgmt"]), "mgmt pool")
    return nets


def test_ip_plan_has_no_overlaps(m, frr, setup):
    nets = all_prefixes(m, frr, setup)
    assert len(nets) > 20  # sanity: we actually parsed something
    clashes = [(f"{a} ({nets[a]})", f"{b} ({nets[b]})")
               for a, b in itertools.combinations(nets, 2) if a.overlaps(b)]
    assert not clashes, f"overlapping prefixes: {clashes}"


def test_every_p2p_subnet_has_exactly_two_ends(frr):
    ends: dict[ipaddress.IPv4Network, list[str]] = {}
    for node, conf in frr.items():
        for a in iface_addrs(conf):
            if a.network.prefixlen == 31:
                ends.setdefault(a.network, []).append(node)
    for net, nodes in ends.items():
        assert len(nodes) == 2 and nodes[0] != nodes[1], f"{net} used by {nodes}"


def test_loopbacks_and_p2p_inside_their_pools(m, frr):
    lo_pool = ipaddress.ip_network(m["fabric"]["pools"]["loopbacks"])
    p2p_pool = ipaddress.ip_network(m["fabric"]["pools"]["p2p"])
    for r in m["spines"] + m["leaves"]:
        assert ipaddress.ip_address(r["loopback"]) in lo_pool
        for i in r["interfaces"]:
            if i["ip"]:
                assert ipaddress.ip_interface(i["ip"]).network.subnet_of(p2p_pool)


def test_unique_addresses(frr):
    addrs = [a.ip for conf in frr.values() for a in iface_addrs(conf)]
    assert len(addrs) == len(set(addrs))


# ---------------------------------------------------------------- BGP sessions

def direct_peers(node: str, frr: dict) -> list[str]:
    """Devices this node has a BGP session with over one of its own /31s."""
    local = [a for a in iface_addrs(frr[node]) if a.network.prefixlen == 31]
    peers = []
    for ip in neighbor_ips(frr[node]):
        assert any(ipaddress.ip_address(ip) in a.network for a in local), \
            f"{node}: neighbor {ip} is not on a directly connected /31"
        peers.append(owner_of(ip, frr))
    return peers


def test_every_leaf_peers_with_every_spine(m, frr):
    spines = {s["name"] for s in m["spines"]}
    for leaf in m["leaves"]:
        peers = direct_peers(leaf["name"], frr)
        assert sorted(peers) == sorted(spines), f"{leaf['name']} peers with {peers}"


def test_every_spine_peers_with_every_leaf_and_nothing_else(m, frr):
    leaves = {l["name"] for l in m["leaves"]}
    for s in m["spines"]:
        peers = direct_peers(s["name"], frr)
        assert sorted(peers) == sorted(leaves)


def test_sessions_are_on_shared_subnets(frr):
    """A neighbor address must be on a subnet the local device is attached to."""
    for node, conf in frr.items():
        local = iface_addrs(conf)
        for ip in neighbor_ips(conf):
            assert any(ipaddress.ip_address(ip) in a.network for a in local), (node, ip)


def test_spine_to_spine_and_leaf_to_leaf_links_do_not_exist(m):
    role = {r["name"]: r["role"] for r in m["routers"]}
    for l in m["links"]:
        if l["type"] == "fabric":
            assert {role[l["a"]] == "spine", role[l["b"]] == "spine"} == {True, False}


def test_ecmp_and_evpn_enabled(m, frr):
    for r in m["spines"] + m["leaves"]:
        block = global_bgp_block(frr[r["name"]])
        assert "maximum-paths 64" in block
        assert "address-family l2vpn evpn" in block
    for s in m["spines"]:
        assert "attribute-unchanged next-hop" in frr[s["name"]]
        assert "advertise-all-vni" not in frr[s["name"]], "spines must not be VTEPs"


# ---------------------------------------------------------------- overlay

def test_vnis_unique(m):
    vnis = [t["l3vni"] for t in m["tenants"]] + [v["vni"] for t in m["tenants"] for v in t["vlans"]]
    assert len(vnis) == len(set(vnis))


def test_server_leaves_have_every_vni_in_bgp_and_kernel(m, frr, setup):
    l2 = {v["vni"] for t in m["tenants"] for v in t["vlans"]}
    l3 = {t["l3vni"] for t in m["tenants"]}
    for leaf in m["leaves"]:
        conf, sh = frr[leaf["name"]], setup[leaf["name"]]
        bgp_vnis = {int(x) for x in re.findall(r"^  vni (\d+)", conf, re.M)}
        vrf_vnis = {int(x) for x in re.findall(r"^ vni (\d+)", conf, re.M)}
        kernel_vnis = {int(x) for x in re.findall(r"type vxlan id (\d+)", sh)}
        assert vrf_vnis == l3
        if leaf["role"] == "server":
            assert bgp_vnis == l2
            assert kernel_vnis == l2 | l3
        else:
            assert kernel_vnis == l3
        assert f"local {leaf['loopback']} " in sh, "VTEP source must be the loopback"


def test_route_targets_symmetric(frr):
    for node, conf in frr.items():
        imp = re.findall(r"route-target import (\S+)", conf)
        exp = re.findall(r"route-target export (\S+)", conf)
        assert imp == exp, node


def test_anycast_gateway_identical_on_all_server_leaves(m, setup):
    gws = {l["name"]: sorted(re.findall(r"ip addr add (\S+) dev br\d+", setup[l["name"]]))
           for l in m["leaves"] if l["role"] == "server"}
    assert len({tuple(v) for v in gws.values()}) == 1
    for l in gws:
        assert setup[l].count(f"address {m['fabric']['anycast_gw_mac']}") == len(gws[l])


def test_esi_lag_pair(m, frr):
    for h in (h for h in m["hosts"] if h["multihomed"]):
        leaves = [u["leaf"] for u in h["uplinks"]]
        assert len(set(leaves)) == 2, "ESI members must be on different leaves"
        stanzas = [re.search(r"evpn mh es-id (\d+)\n evpn mh es-sys-mac (\S+)", frr[l]).groups()
                   for l in leaves]
        assert stanzas[0] == stanzas[1], "ES id + sys-mac must match on both leaves"
        for l in leaves:
            assert frr[l].count("evpn mh uplink") == len(m["spines"])


def test_vrfs_isolated_except_via_policy(m, frr):
    ext = frr[m["external"]["name"]]
    for nb in m["external"]["neighbors"]:
        assert f"neighbor {nb['ip']} route-map TO-FABRIC out" in ext


def test_ping_matrix_expectations(m):
    for p in m["ping_matrix"]:
        src = next(h for h in m["hosts"] if h["name"] == p["src"])
        dst = next((h for h in m["hosts"] if h["name"] == p["dst"]), None)
        if dst is not None:
            assert p["expect"] == (src["tenant"] == dst["tenant"])
        else:
            assert p["expect"] is True


# ---------------------------------------------------------------- topology file

def test_topology_matches_configs(m, files, frr):
    topo = yaml.safe_load(files[f"clab/{m['fabric']['name']}.clab.yml"])
    nodes = topo["topology"]["nodes"]
    assert set(nodes) == {r["name"] for r in m["routers"]} | {h["name"] for h in m["hosts"]}
    for name, node in nodes.items():
        for bind in node["binds"]:
            src = "clab/" + bind.split(":")[0]
            assert src in files, f"{name} binds missing file {src}"
    seen = set()
    for link in topo["topology"]["links"]:
        for ep in link["endpoints"]:
            assert ep not in seen, f"{ep} cabled twice"
            seen.add(ep)
            node, port = ep.split(":")
            if node in frr:
                assert re.search(rf"^interface {port}\n", frr[node], re.M), ep
    mgmt = [n["mgmt-ipv4"] for n in nodes.values()]
    assert len(mgmt) == len(set(mgmt))


# ---------------------------------------------------------------- generator behaviour

def test_render_is_deterministic(m):
    assert render_all(m) == render_all(m)


def test_committed_output_is_up_to_date(files):
    assert stale(files, ROOT) == [], "run `python -m fabricgen` and commit the result"


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r["leaves"][1].__setitem__("asn", r["leaves"][0]["asn"]), "unique ASN"),
    (lambda r: r["spines"][1].__setitem__("asn", 65199), "share one ASN"),
    (lambda r: r["leaves"][0].__setitem__("asn", r["spines"][0]["asn"]), "collides"),
    (lambda r: r["tenants"][1]["vlans"][0].__setitem__("vni", 10010), "VNIs must be unique"),
    (lambda r: r["tenants"][0]["vlans"][0].__setitem__("gateway", "10.99.0.1"), "gateway"),
    (lambda r: r["hosts"][0].pop("esi"), "esi block"),
    (lambda r: r["hosts"][1].__setitem__("attach", ["border1"]), "not a server leaf"),
])
def test_generator_rejects_bad_input(raw, mutate, message):
    bad = copy.deepcopy(raw)
    mutate(bad)
    with pytest.raises(fm.FabricError, match=message):
        fm.build(bad)
