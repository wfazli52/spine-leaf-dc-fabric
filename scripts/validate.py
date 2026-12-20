#!/usr/bin/env python3
"""Validate a deployed lab against fabric.yml.

Runs FRR show commands (JSON output) and pings inside the containerlab
containers with `docker exec`, then asserts the fabric is healthy:

  1. every underlay eBGP session (IPv4 + L2VPN EVPN) is Established
  2. border per-VRF sessions to the external router are Established
  3. ECMP: every leaf reaches every other leaf loopback via all spines
  4. every expected L2/L3 VNI is up and has remote VTEPs
  5. EVPN type-2 / type-3 / type-5 routes and the ESI-LAG are present
  6. end-to-end pings match the expected reachability matrix
     (same VRF reachable, cross-VRF blocked, external prefixes reachable)

Usage (inside WSL, after `containerlab deploy`):
    sudo python3 scripts/validate.py            # waits up to 120 s for BGP
    sudo python3 scripts/validate.py --wait 0 --skip-ping
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fabricgen import model as fm  # noqa: E402

GREEN, RED, DIM, END = "\033[32m", "\033[31m", "\033[2m", "\033[0m"


class Lab:
    def __init__(self, name: str, docker: str):
        self.prefix = f"clab-{name}-"
        self.docker = docker.split()

    def exec(self, node: str, *cmd: str, timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run([*self.docker, "exec", self.prefix + node, *cmd],
                              capture_output=True, text=True, timeout=timeout)

    def vtysh(self, node: str, command: str):
        r = self.exec(node, "vtysh", "-c", command)
        if r.returncode != 0:
            raise RuntimeError(f"{node}: `{command}` failed: {r.stderr.strip() or r.stdout.strip()}")
        out = r.stdout.strip()
        return json.loads(out) if out.startswith(("{", "[")) else out


class Report:
    def __init__(self):
        self.passed = self.failed = 0

    def check(self, ok: bool, what: str, detail: str = "") -> bool:
        if ok:
            self.passed += 1
            print(f"  {GREEN}PASS{END} {what}")
        else:
            self.failed += 1
            print(f"  {RED}FAIL{END} {what}" + (f"  {DIM}{detail}{END}" if detail else ""))
        return ok

    def section(self, title: str):
        print(f"\n== {title}")


def peer_states(summary: dict, afi: str) -> dict[str, str]:
    return {ip: p.get("state", "?") for ip, p in summary.get(afi, {}).get("peers", {}).items()}


def count_evpn_routes(data) -> int:
    """FRR's EVPN route JSON is {rd: {prefix: {...}}, numPrefix: N, ...}."""
    if isinstance(data, dict):
        if isinstance(data.get("numPrefix"), int):
            return data["numPrefix"]
        return sum(1 for k, v in data.items() if isinstance(v, dict) and k.startswith("[")) + \
            sum(count_evpn_routes(v) for k, v in data.items()
                if isinstance(v, dict) and not k.startswith("["))
    return 0


def wait_for_bgp(lab: Lab, m: dict, wait: int) -> None:
    deadline = time.time() + wait
    nodes = m["spines"] + m["leaves"]
    while True:
        try:
            down = [n["name"] for n in nodes
                    if any(s != "Established" for s in
                           peer_states(lab.vtysh(n["name"], "show bgp summary json"),
                                       "ipv4Unicast").values())]
        except Exception as e:  # containers still booting
            down = [str(e)]
        if not down or time.time() >= deadline:
            return
        print(f"{DIM}waiting for BGP on {', '.join(down)[:80]} ...{END}")
        time.sleep(5)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "fabric.yml"))
    ap.add_argument("--docker", default="docker", help='docker command, e.g. "sudo docker"')
    ap.add_argument("--wait", type=int, default=120, help="seconds to wait for BGP convergence")
    ap.add_argument("--skip-ping", action="store_true")
    args = ap.parse_args()

    m = fm.build(fm.load(args.config))
    lab = Lab(m["fabric"]["name"], args.docker)
    rep = Report()

    probe = lab.exec(m["spines"][0]["name"], "true")
    if probe.returncode != 0:
        print(f"Cannot reach container {lab.prefix}{m['spines'][0]['name']}: {probe.stderr.strip()}\n"
              "Is the lab deployed? `sudo containerlab deploy -t clab/dcfabric.clab.yml`")
        return 2

    wait_for_bgp(lab, m, args.wait)

    # 1. underlay + overlay sessions ------------------------------------------
    rep.section("eBGP underlay (IPv4) and EVPN overlay sessions")
    for n in m["spines"] + m["leaves"]:
        s = lab.vtysh(n["name"], "show bgp summary json")
        v4, evpn = peer_states(s, "ipv4Unicast"), peer_states(s, "l2VpnEvpn")
        for nb in n["neighbors"]:
            rep.check(v4.get(nb["ip"]) == "Established",
                      f"{n['name']} -> {nb['name']} ({nb['ip']}) ipv4", f"state={v4.get(nb['ip'])}")
            rep.check(evpn.get(nb["ip"]) == "Established",
                      f"{n['name']} -> {nb['name']} ({nb['ip']}) l2vpn evpn", f"state={evpn.get(nb['ip'])}")

    # 2. border VRF sessions ---------------------------------------------------
    rep.section("Border leaf per-VRF eBGP to the external router")
    border = next(l for l in m["leaves"] if l["handoffs"])
    for h in border["handoffs"]:
        s = lab.vtysh(border["name"], f"show bgp vrf {h['tenant']} summary json")
        st = peer_states(s, "ipv4Unicast").get(h["peer_ip"])
        rep.check(st == "Established", f"{border['name']} vrf {h['tenant']} -> {h['peer']} ({h['peer_ip']})",
                  f"state={st}")

    # 3. ECMP --------------------------------------------------------------------
    rep.section("ECMP: leaf-to-leaf loopbacks via every spine")
    for a in m["leaves"]:
        for b in m["leaves"]:
            if a is b:
                continue
            pfx = f"{b['loopback']}/32"
            r = lab.vtysh(a["name"], f"show ip route {pfx} json")
            hops = [h for e in r.get(pfx, []) if e.get("selected") for h in e.get("nexthops", [])
                    if h.get("active")]
            rep.check(len(hops) == len(m["spines"]), f"{a['name']} -> {b['name']} {pfx}",
                      f"{len(hops)} active next hops, want {len(m['spines'])}")

    # 4. VNIs ----------------------------------------------------------------------
    rep.section("EVPN VNIs")
    for leaf in m["leaves"]:
        vnis = lab.vtysh(leaf["name"], "show evpn vni json")
        expected = [(v["vni"], "L2") for v in leaf["vlans"]] + [(v["l3vni"], "L3") for v in leaf["vrfs"]]
        for vni, kind in expected:
            info = vnis.get(str(vni))
            ok = info is not None and str(info.get("type", kind)).upper().startswith(kind)
            if ok and kind == "L2" and "numRemoteVteps" in info:
                ok = info["numRemoteVteps"] not in (0, "n/a")
            rep.check(ok, f"{leaf['name']} {kind}VNI {vni}", json.dumps(info)[:120] if info else "missing")

    # 6. pings (before route checks: traffic populates MAC/IP type-2 routes) ---
    if not args.skip_ping:
        rep.section("End-to-end reachability")
        for p in m["ping_matrix"]:
            r = lab.exec(p["src"], "ping", "-c", "3", "-W", "1", "-i", "0.3", p["dst_ip"])
            reachable = r.returncode == 0
            verdict = "reachable" if reachable else "unreachable"
            rep.check(reachable == p["expect"],
                      f"{p['src']} -> {p['dst']} {p['dst_ip']}: {verdict} [{p['path']}]",
                      "expected " + ("reachable" if p["expect"] else "blocked"))

    # 5. EVPN routes + ESI ------------------------------------------------------
    rep.section("EVPN routes")
    for leaf in m["leaves"]:
        t3 = count_evpn_routes(lab.vtysh(leaf["name"], "show bgp l2vpn evpn route type multicast json"))
        rep.check(t3 > 0, f"{leaf['name']} type-3 (IMET / VTEP discovery): {t3}")
        t5 = count_evpn_routes(lab.vtysh(leaf["name"], "show bgp l2vpn evpn route type prefix json"))
        rep.check(t5 > 0, f"{leaf['name']} type-5 (IP prefix): {t5}")
        if leaf["role"] == "server" and not args.skip_ping:
            t2 = count_evpn_routes(lab.vtysh(leaf["name"], "show bgp l2vpn evpn route type macip json"))
            rep.check(t2 > 0, f"{leaf['name']} type-2 (MAC/IP): {t2}")
        if leaf["bonds"]:
            es = lab.vtysh(leaf["name"], "show evpn es json")
            rep.check(bool(es), f"{leaf['name']} ESI-LAG ethernet segment present",
                      json.dumps(es)[:120])

    rep.section("External prefixes imported into every VRF (type-5)")
    for leaf in m["leaves"]:
        for v in leaf["vrfs"]:
            for p in m["external"]["prefixes"]:
                r = lab.vtysh(leaf["name"], f"show ip route vrf {v['name']} {p} json")
                rep.check(bool(r.get(p)), f"{leaf['name']} vrf {v['name']} has {p}")

    print(f"\n{rep.passed} passed, {rep.failed} failed")
    return 0 if rep.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
