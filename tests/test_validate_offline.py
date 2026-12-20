"""Exercise scripts/validate.py without Docker by faking FRR's JSON replies.

The fake answers are shaped like FRR 10.x `vtysh -c '... json'` output. This
checks the validator's logic (what it asks, how it judges answers); it does
not prove the live lab works — that is what running validate.py is for.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys

import pytest

from fabricgen import model as fm
from fabricgen.render import ROOT

spec = importlib.util.spec_from_file_location("validate", ROOT / "scripts" / "validate.py")
validate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validate)


class FakeLab:
    """Answers like a healthy fabric; `broken` names things to break."""

    def __init__(self, m, broken=()):
        self.m = m
        self.broken = set(broken)
        self.nodes = {n["name"]: n for n in m["routers"]}
        self.hosts = {h["name"]: h for h in m["hosts"]}

    def exec(self, node, *cmd, timeout=20):
        rc = 0
        if cmd[0] == "ping":
            dst = cmd[-1]
            src = self.hosts[node]
            exp = next(p for p in self.m["ping_matrix"] if p["src"] == node and p["dst_ip"] == dst)
            rc = 0 if exp["expect"] else 1
            if "leak" in self.broken and not exp["expect"]:
                rc = 0
        return subprocess.CompletedProcess(cmd, rc, "", "")

    def vtysh(self, node, c):
        n = self.nodes[node]
        if c == "show bgp summary json":
            peers = {nb["ip"]: {"state": "Established"} for nb in n["neighbors"]}
            if "session" in self.broken and node == "leaf3":
                peers[n["neighbors"][1]["ip"]] = {"state": "Active"}
            return {"ipv4Unicast": {"peers": peers}, "l2VpnEvpn": {"peers": dict(peers)}}
        if c.startswith("show bgp vrf"):
            return {"ipv4Unicast": {"peers": {h["peer_ip"]: {"state": "Established"}
                                              for h in n["handoffs"]}}}
        if c.startswith("show ip route vrf"):
            p = c.split()[5]
            return {p: [{"selected": True}]}
        if c.startswith("show ip route"):
            p = c.split()[3]
            hops = [{"active": True} for _ in self.m["spines"]]
            if "ecmp" in self.broken:
                hops = hops[:1]
            return {p: [{"selected": True, "nexthops": hops}]}
        if c == "show evpn vni json":
            out = {str(v["vni"]): {"type": "L2", "numRemoteVteps": 2} for v in n["vlans"]}
            out.update({str(v["l3vni"]): {"type": "L3"} for v in n["vrfs"]})
            return out
        if c.startswith("show bgp l2vpn evpn route"):
            return {"10.0.0.11:2": {"[3]:[0]:[32]:[10.0.0.11]": {}}, "numPrefix": 4}
        if c == "show evpn es json":
            return [{"esi": "03:44:38:39:ff:ff:01:00:00:01", "vteps": [{}, {}]}]
        raise AssertionError(f"unexpected command {c!r}")


@pytest.fixture()
def run(monkeypatch, capsys):
    m = fm.build(fm.load(ROOT / "fabric.yml"))

    def _run(broken=()):
        fake = FakeLab(m, broken)
        monkeypatch.setattr(validate.Lab, "exec", lambda self, *a, **k: fake.exec(*a, **k))
        monkeypatch.setattr(validate.Lab, "vtysh", lambda self, *a: fake.vtysh(*a))
        monkeypatch.setattr(sys, "argv", ["validate.py", "--wait", "0"])
        rc = validate.main()
        return rc, capsys.readouterr().out
    return _run


def test_healthy_fabric_passes(run):
    rc, out = run()
    assert rc == 0, out
    assert " 0 failed" in out


@pytest.mark.parametrize("broken, needle", [
    ("session", "FAIL leaf3 -> spine2"),
    ("ecmp", "FAIL leaf1 -> leaf2"),
    ("leak", "FAIL host1 -> host4"),
])
def test_faults_are_detected(run, broken, needle):
    rc, out = run([broken])
    assert rc == 1
    assert needle in out.replace("\033[31m", "").replace("\033[0m", "")


def test_count_evpn_routes_handles_shapes():
    assert validate.count_evpn_routes({"numPrefix": 7}) == 7
    assert validate.count_evpn_routes({"rd1": {"[2]:[0]:[48]:[aa]": {}, "[2]:[0]:[48]:[bb]": {}}}) == 2
    assert validate.count_evpn_routes({}) == 0
