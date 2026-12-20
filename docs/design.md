# Design: why spine-leaf, and why this one

This document explains the choices behind the fabric in this repo, starting
with the big one: why modern data centers are built as a two-tier **spine-leaf
(folded Clos)** network instead of the classic three-tier
**access / aggregation / core** design.

## 1. The two designs at a glance

**Three-tier (pre-2010 campus-style DC):**

```
            core1 ===== core2              L3
           /    \       /    \
        agg1 ==== agg2     agg3 ==== agg4  L2/L3 boundary, FHRP (HSRP/VRRP)
        / | \    / | \
     acc1 acc2 acc3 ...                    L2, spanning tree
```

* Servers hang off access switches; VLANs stretch up to an aggregation pair.
* Spanning tree (STP) blocks redundant links to avoid L2 loops, so **half of the
  uplinks carry no traffic** in steady state.
* Traffic between pods crosses access, aggregation, core, aggregation, access:
  **up to 5 switch hops**, and the hop count depends on where the servers are.

**Spine-leaf (this lab):**

```
      spine1        spine2            every leaf connects to every spine
      / | | \       / | | \           no leaf-leaf or spine-spine links
  leaf1 leaf2 leaf3 border1
```

* Every leaf has one link to every spine. All links are **routed (L3)** and all
  are **active at once** (ECMP), with no spanning tree in the fabric.
* Any server reaches any other server in **exactly 3 switch hops**
  (leaf, spine, leaf), so latency is the same between any two racks.

## 2. Traffic patterns changed

Three-tier was built for **north-south** traffic: clients outside talking to a
server inside. Modern applications (microservices, distributed storage,
virtualization, AI/ML training) are dominated by **east-west** traffic: server
to server inside the data center, often 70-80 % or more of the total. A design
that sends east-west traffic up through an STP-pruned aggregation pair and a
core is the wrong shape. Spine-leaf gives every pair of racks the same
equal-cost paths.

## 3. Oversubscription math

**Oversubscription ratio** = total server-facing bandwidth on a switch / total
uplink bandwidth. 1:1 is non-blocking; 3:1 means that if every server transmits
at line rate toward other racks, each gets a third of its port speed.

### Spine-leaf leaf (the hardware in `fabric.yml`)

Leaf: 48 x 25G server ports + 8 x 100G uplinks.

| Spines (uplinks used) | Downlink | Uplink | Oversubscription |
|---|---|---|---|
| 2 (this lab) | 48 x 25G = 1,200G | 2 x 100G = 200G | **6 : 1** |
| 4 | 1,200G | 400G | **3 : 1** (typical enterprise target) |
| 6 | 1,200G | 600G | **2 : 1** |
| 8 | 1,200G | 800G | **1.5 : 1** |

Because all uplinks forward at once, **adding a spine directly lowers the ratio**
with no recabling of servers. Bandwidth scales horizontally.

Fabric size with 32-port 100G spines and 8 spines: up to 32 leaves x 48 =
**1,536 servers at 25G, 1.5 : 1**, every pair 3 hops apart. A third tier
(super-spine) extends this further when needed.

### Three-tier, with STP

Access: 48 x 10G servers, 2 x 40G uplinks to an aggregation pair.

| Stage | Down | Up (usable) | Ratio |
|---|---|---|---|
| Access | 48 x 10G = 480G | 2 x 40G, but STP blocks one = **40G** | **12 : 1** |
| Aggregation (20 access switches) | 20 x 40G = 800G | 2 x 100G to core = 200G | **4 : 1** |
| End-to-end across the core | | | **12 x 4 = 48 : 1** |

Oversubscription **compounds** at every tier, and STP wastes half the uplinks.
Even with vPC/MLAG un-blocking the access uplinks (6 : 1 at access), you still
compound at aggregation: 6 x 4 = 24 : 1 for inter-pod traffic.

## 4. Failure domains

| Failure | Three-tier impact | Spine-leaf impact (this lab) |
|---|---|---|
| One uplink | STP reconverges (seconds with RSTP, up to 50 s with 802.1D); traffic may black-hole meanwhile | BGP + BFD withdraw one ECMP path in under 1 s; the rest keep forwarding |
| One aggregation / spine switch | Half the capacity of a **whole pod** gone; FHRP failover for every VLAN | **1/N** of fabric capacity gone (50 % with 2 spines, 25 % with 4, 12.5 % with 8); every leaf still has a path |
| One access / leaf switch | Single-homed servers on it are down | Same for single-homed servers; **dual-homed servers (host1, ESI-LAG) keep running** over the other leaf |
| L2 loop / broadcast storm | Can melt the whole VLAN, which spans the pod | VLANs are local to the leaf's bridge; between leaves only VXLAN-encapsulated, BGP-controlled traffic crosses the fabric, so a storm stays in one rack |
| Control plane bug / misconfig | STP root election issue can affect everything in the L2 domain | Each leaf is its own ASN and its own BGP speaker; a bad leaf withdraws only its own routes |

The key point: **in spine-leaf the blast radius of any one failure is one
device and an even share of bandwidth**, not a pod.

## 5. Why these protocol choices

### eBGP underlay, RFC 7938 ASN plan
* **Spines share one ASN (65100); each leaf has its own (65101-65104).** BGP's
  AS-path loop detection then makes leaf -> spine -> leaf the only valid path.
  A route can never go leaf -> spine1 -> leaf -> spine2 ("valley" routing)
  because the spine ASN would appear twice. No filters needed.
* BGP scales to thousands of peers, has per-neighbor policy, and is the same
  protocol as the overlay, so there is one protocol to learn and troubleshoot
  instead of OSPF + BGP.
* `maximum-paths 64` + `bgp bestpath as-path multipath-relax` = **ECMP** across
  every spine. The kernel hashes on L3+L4 (`fib_multipath_hash_policy=1`), so
  different flows spread over both spines while each flow stays in order.
* **BFD** (3 x 300 ms by default) detects a dead link far faster than BGP
  holdtimers.
* Point-to-point links are **/31s** (RFC 3021): no wasted addresses.

### BGP EVPN + VXLAN overlay
* **VXLAN** wraps tenant Ethernet frames in UDP/4789 so they cross the routed
  fabric. That gives L2 adjacency where an application needs it (VM mobility,
  clustering) without stretching spanning tree.
* **EVPN** is the control plane: leaves advertise MAC and IP addresses in BGP
  (type-2), VTEP membership (type-3) and IP prefixes (type-5) instead of
  learning by flooding. ARP suppression (`neigh_suppress`) answers ARP locally.
* **Explicit route-targets** (`65000:<VNI>`): with a different ASN per leaf,
  auto-derived `ASN:VNI` targets would never match between leaves.
* Spines run `attribute-unchanged next-hop` for EVPN: they relay routes but are
  not VTEPs, so the next hop must stay the originating leaf's loopback.

### Tenants: VRFs, L2VNIs and L3VNIs (symmetric IRB)
* Each tenant is a VRF (`RED`, `BLUE`) with **one L3VNI** for routed traffic
  between leaves, and **one L2VNI per VLAN** for bridged traffic.
* **Symmetric IRB:** the ingress leaf routes into the L3VNI, the egress leaf
  routes out of it. Leaves only need the VLANs they actually host, which scales
  better than asymmetric IRB (where every leaf needs every VLAN).
* **Distributed anycast gateway:** every leaf owns the same gateway IP and MAC
  for each VLAN (`10.10.10.1`, `00:00:5e:00:01:01`). Servers always route at
  their first hop, and a moved VM keeps its gateway.
* VRFs are isolated: RED and BLUE cannot reach each other (validated).

### ESI-LAG instead of vendor MLAG
* host1 is dual-homed to leaf1 and leaf2 with LACP. Instead of a proprietary
  MLAG/vPC peer link, the two leaves use **EVPN multihoming** (RFC 7432):
  both bonds share an **Ethernet Segment ID** and LACP system MAC, so the host
  sees one LACP partner. EVPN type-1/type-4 routes handle aliasing and
  designated-forwarder election.
* No peer link means no peer-link failure mode, and it works across vendors.

### Border leaf
* External connectivity lands on a dedicated **border leaf**, keeping WAN/edge
  churn away from server leaves.
* One 802.1Q sub-interface and one eBGP session **per VRF** (VRF-lite hand-off)
  to the external router. The external router advertises only its own prefixes
  (route-map `TO-FABRIC`), so it cannot accidentally leak routes between tenants.

## 6. What this lab simplifies

* Two spines (production: 4+ for a 3 : 1 or better ratio and smaller failure impact).
* The external router is a single FRR container standing in for a WAN edge or firewall.
* Software data plane (Linux kernel VXLAN) instead of switch ASICs; the control
  plane (BGP, EVPN, BFD, ESI) is the same.
