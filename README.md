# Spine-Leaf Data Center Fabric: eBGP underlay, BGP EVPN/VXLAN overlay

[![CI](https://github.com/wfazli52/spine-leaf-dc-fabric/actions/workflows/ci.yml/badge.svg)](https://github.com/wfazli52/spine-leaf-dc-fabric/actions/workflows/ci.yml)

A complete, reproducible data center fabric lab built with free tools
(**FRRouting** + **containerlab**), with every config generated from one YAML
source of truth and checked by automated tests.

* **2 spines, 4 leaves**: 3 server leaves (leaf1 + leaf2 form an **EVPN ESI-LAG
  pair**, the standards-based MLAG replacement) and 1 **border leaf**
* **eBGP underlay** with an RFC 7938 ASN plan, /31 links, BFD and **ECMP** over both spines
* **BGP EVPN / VXLAN overlay**: 2 tenants (VRFs `RED`, `BLUE`), 4 **L2VNIs**,
  2 **L3VNIs** (symmetric IRB), distributed anycast gateway, ARP suppression
* **Border leaf** handing each VRF to an external router over 802.1Q sub-interfaces
* **5 Linux servers** for end-to-end ping tests, one dual-homed with LACP
* **Python + Jinja2 generator**, **35 pytest tests**, and a **live validation script**
* Docs: IP/ASN/VNI plan, Mermaid diagram, cabling matrix, design rationale

```mermaid
flowchart TB
  ext["ext-rtr AS 65200<br/>192.0.2.1 / 198.51.100.1"]
  subgraph S["Spines AS 65100"]
    spine1 & spine2
  end
  subgraph L["Leaves, one ASN each"]
    leaf1["leaf1 AS 65101"] & leaf2["leaf2 AS 65102"] & leaf3["leaf3 AS 65103"] & border1["border1 AS 65104"]
  end
  spine1 & spine2 --- leaf1 & leaf2 & leaf3 & border1
  border1 ===|"dot1q 100 RED / 200 BLUE"| ext
  leaf1 & leaf2 ---|ESI-LAG| host1(["host1 RED v10"])
  leaf1 --- host4(["host4 BLUE v30"])
  leaf3 --- host2(["host2 RED v10"]) & host3(["host3 RED v20"]) & host5(["host5 BLUE v40"])
```

Full diagram: [docs/topology.md](docs/topology.md).

## What it demonstrates

| Test (from `scripts/validate.py`) | Proves |
|---|---|
| host1 to host2, both VLAN 10 on different leaves | L2VNI bridging over VXLAN (EVPN type-2/3) |
| host1 (VLAN 10) to host3 (VLAN 20) | L3VNI routing, symmetric IRB, anycast gateway |
| host1 (RED) to host4 (BLUE) **fails** | Tenant isolation between VRFs |
| every host to 192.0.2.1 / 198.51.100.1 | Border leaf, per-VRF eBGP, EVPN type-5 |
| every leaf has 2 next hops to every other leaf | ECMP across both spines |
| leaf1 + leaf2 share Ethernet Segment 1 | EVPN multihoming (ESI-LAG) |

## Repository layout

```
fabric.yml                 single source of truth (ASNs, loopbacks, tenants, hosts)
fabricgen/                 generator: model.py derives /31s, ports, peers; render.py runs Jinja2
templates/                 Jinja2: frr.conf, data-plane setup.sh, topology, docs
clab/dcfabric.clab.yml     generated containerlab topology
clab/configs/<node>/       generated FRR config + Linux data-plane script per node
scripts/validate.py        live checks via docker exec + vtysh JSON
scripts/lab.sh             up / validate / cli / down helper
tests/                     pytest: generated output + offline validator tests
docs/                      design, IP plan, cabling matrix, topology, Windows guide
```

## Quick start

```bash
pip install -r requirements.txt
python -m fabricgen          # render all configs and generated docs
python -m pytest -q          # 35 tests, no Docker needed
python -m fabricgen --check  # CI-style: fail if generated files are stale
```

Live lab (Linux or WSL2 with Docker and containerlab, see
[docs/run-on-windows.md](docs/run-on-windows.md)):

```bash
sudo containerlab deploy -t clab/dcfabric.clab.yml
sudo python3 scripts/validate.py
sudo containerlab destroy -t clab/dcfabric.clab.yml --cleanup
```

## How the generator works

`fabric.yml` only lists what a human decides: names, ASNs, loopbacks, tenants,
VLANs, hosts and which leaves they plug into. `fabricgen/model.py` derives the
rest: allocates a /31 per leaf-spine link from the P2P pool, assigns ports,
builds BGP neighbor lists from both ends of each link, creates ESI bonds for
dual-homed hosts, assigns management IPs, and computes the expected
reachability matrix. It refuses invalid input (duplicate leaf ASNs, spines in
different ASNs, duplicate VNIs, gateways outside their subnet, a dual-homed host
without an ESI, ...). Templates then only print.

## What the tests check

`tests/test_generated.py` parses the **rendered** configs back in, so a
template bug fails the build, not just a bad YAML value:

* **ASNs:** leaf ASNs unique, spines share one ASN, none collide, all private
* **IP plan:** no two prefixes overlap anywhere (loopbacks, /31s, tenant
  subnets, hand-offs, mgmt), each /31 has exactly two ends, all inside their pools
* **Peering:** every leaf peers with every spine (and only spines) over a
  directly connected /31; spines peer with every leaf and nothing else
* **Overlay:** VNIs unique, every server leaf has every VNI in both BGP and the
  kernel, VTEP source is the loopback, route-targets symmetric, anycast gateway
  identical on all leaves, ESI identical on both members of the pair
* **Topology:** every containerlab link lands on a configured interface, no
  port cabled twice, all bind-mounted files exist
* **Generator:** deterministic output, committed output up to date, 7 kinds of
  bad input rejected

`tests/test_validate_offline.py` drives `validate.py` with faked FRR JSON to
prove it passes a healthy fabric and catches a down session, lost ECMP and a
VRF leak.

## Docs

* [docs/design.md](docs/design.md): why spine-leaf beats three-tier
  (oversubscription math, failure domains), and why eBGP, EVPN, ESI-LAG
* [docs/ip-plan.md](docs/ip-plan.md): IP, ASN, VNI and route-target tables (generated)
* [docs/cabling-matrix.md](docs/cabling-matrix.md): port-to-port physical build (generated)
* [docs/topology.md](docs/topology.md): Mermaid topology + overlay view (generated)
* [docs/run-on-windows.md](docs/run-on-windows.md): WSL2 + Docker + containerlab setup

## Status

| Step | Status |
|---|---|
| Config generation | Done: 37 files rendered from `fabric.yml` |
| Offline tests | 35 / 35 passing (Python 3.14, Windows 11) |
| Live containerlab deploy + `validate.py` | Not yet run: the build machine has no WSL2/Docker. Follow [docs/run-on-windows.md](docs/run-on-windows.md) |

## Tools

FRRouting 10.2 · containerlab · Docker · Linux VXLAN/VRF/bonding · Python 3 ·
Jinja2 · PyYAML · pytest · Mermaid
