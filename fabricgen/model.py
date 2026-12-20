"""Build a fully-resolved fabric model from fabric.yml.

The YAML is intentionally terse (names, ASNs, loopbacks, tenants, hosts). This
module derives everything else — point-to-point /31s, port assignments, BGP
neighbors, ESI bonds, management IPs — so the templates only have to print.
"""
from __future__ import annotations

import ipaddress
from pathlib import Path

import yaml


class FabricError(ValueError):
    """Raised when fabric.yml describes an invalid fabric."""


def load(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _iface(name, ip=None, peer=None, peer_port=None, phys=None, desc=None):
    return {"name": name, "ip": ip, "peer": peer, "peer_port": peer_port,
            "phys": phys, "desc": desc or (f"to {peer}:{peer_port}" if peer else "")}


def build(raw: dict) -> dict:
    f = raw["fabric"]
    phys = raw.get("physical", {})
    spines_raw, leaves_raw = raw["spines"], raw["leaves"]
    tenants = raw["tenants"]
    hosts_raw = raw["hosts"]
    ext_raw = raw["external"]
    n_spines = len(spines_raw)
    uplink_first = phys.get("leaf_uplink_first_port", 49)

    _validate_input(raw)

    tenant_by_name = {t["name"]: t for t in tenants}
    vlan_by_id = {}
    for t in tenants:
        for v in t["vlans"]:
            vlan_by_id[v["id"]] = {**v, "tenant": t["name"]}

    nodes: dict[str, dict] = {}

    def router(r, role):
        lo = r["loopback"]
        return {"name": r["name"], "role": role, "asn": r["asn"], "loopback": lo,
                "router_id": lo, "rack": r.get("rack"), "ru": r.get("ru"),
                "kind": "frr", "interfaces": [], "neighbors": [],
                "access": [], "bonds": [], "vrfs": [], "vlans": [], "handoffs": []}

    for s in spines_raw:
        nodes[s["name"]] = router(s, "spine")
    for l in leaves_raw:
        nodes[l["name"]] = router(l, l.get("role", "server"))

    # ---- underlay: one /31 per leaf<->spine link, allocated in order --------
    p2p_pool = list(ipaddress.ip_network(f["pools"]["p2p"]).subnets(new_prefix=31))
    needed = len(leaves_raw) * n_spines
    if needed > len(p2p_pool):
        raise FabricError(f"p2p pool too small: need {needed} /31s, have {len(p2p_pool)}")

    links = []
    i = 0
    for li, leaf in enumerate(leaves_raw):
        for si, spine in enumerate(spines_raw):
            net = p2p_pool[i]
            i += 1
            s_ip, l_ip = net[0], net[1]
            s_port, l_port = f"eth{li + 1}", f"eth{si + 1}"
            sn, ln = nodes[spine["name"]], nodes[leaf["name"]]
            sn["interfaces"].append(_iface(s_port, f"{s_ip}/31", leaf["name"], l_port,
                                           phys=f"Ethernet1/{li + 1}"))
            ln["interfaces"].append(_iface(l_port, f"{l_ip}/31", spine["name"], s_port,
                                           phys=f"Ethernet1/{uplink_first + si}"))
            sn["neighbors"].append({"ip": str(l_ip), "asn": leaf["asn"], "name": leaf["name"]})
            ln["neighbors"].append({"ip": str(s_ip), "asn": spine["asn"], "name": spine["name"]})
            links.append({"a": spine["name"], "a_port": s_port, "b": leaf["name"],
                          "b_port": l_port, "subnet": str(net), "type": "fabric",
                          "a_ip": f"{s_ip}/31", "b_ip": f"{l_ip}/31"})

    # ---- overlay: every leaf carries every VRF; server leaves carry VLANs ---
    for l in leaves_raw:
        n = nodes[l["name"]]
        n["vrfs"] = [{"name": t["name"], "table": t["table"], "l3vni": t["l3vni"]}
                     for t in tenants]
        if n["role"] == "server":
            n["vlans"] = [{**v, "tenant": t["name"]} for t in tenants for v in t["vlans"]]

    next_port = {l["name"]: n_spines + 1 for l in leaves_raw}

    def alloc(leaf_name):
        p = next_port[leaf_name]
        next_port[leaf_name] += 1
        return f"eth{p}"

    # ---- hosts ---------------------------------------------------------------
    hosts = []
    for h in hosts_raw:
        vlan = vlan_by_id[h["vlan"]]
        host = {"name": h["name"], "role": "host", "kind": "host", "tenant": h["tenant"],
                "vlan": h["vlan"], "ip": h["ip"], "gateway": vlan["gateway"],
                "multihomed": len(h["attach"]) > 1, "uplinks": [], "rack": None,
                "ru": 30 - 2 * len(hosts)}
        for hi, leaf_name in enumerate(h["attach"]):
            leaf = nodes[leaf_name]
            lport, hport = alloc(leaf_name), f"eth{hi + 1}"
            access_idx = int(lport[3:]) - n_spines
            leaf["interfaces"].append(_iface(lport, None, h["name"], hport,
                                             phys=f"Ethernet1/{access_idx}"))
            entry = {"port": lport, "vlan": h["vlan"], "host": h["name"]}
            if host["multihomed"]:
                esi = h["esi"]
                bond = f"bond{esi['id']}"
                entry["bond"] = bond
                leaf["bonds"].append({"name": bond, "members": [lport], "vlan": h["vlan"],
                                      "es_id": esi["id"], "sys_mac": esi["sys_mac"],
                                      "host": h["name"]})
            leaf["access"].append(entry)
            host["uplinks"].append({"port": hport, "leaf": leaf_name, "leaf_port": lport,
                                    "phys": f"ens1f{hi}"})
            host["rack"] = host["rack"] or leaf["rack"]
            links.append({"a": leaf_name, "a_port": lport, "b": h["name"], "b_port": hport,
                          "subnet": vlan["subnet"], "type": "server",
                          "a_ip": None, "b_ip": h["ip"]})
        hosts.append(host)

    # ---- external router + border hand-off ----------------------------------
    border = nodes[ext_raw["border"]]
    bport = alloc(border["name"])
    xport = "eth1"
    ext = {"name": ext_raw["name"], "role": "external", "kind": "frr", "asn": ext_raw["asn"],
           "loopback": ext_raw["prefixes"][0].split("/")[0],
           "router_id": ext_raw["prefixes"][0].split("/")[0],
           "rack": ext_raw.get("rack"), "ru": ext_raw.get("ru"),
           "prefixes": ext_raw["prefixes"], "interfaces": [], "neighbors": [],
           "access": [], "bonds": [], "vrfs": [], "vlans": [], "handoffs": []}
    border["interfaces"].append(_iface(bport, None, ext["name"], xport,
                                       phys=f"Ethernet1/{int(bport[3:]) - n_spines}"))
    ext["interfaces"].append(_iface(xport, None, border["name"], bport, phys="TenGigE0/0/0/0"))
    for ho in ext_raw["handoffs"]:
        net = ipaddress.ip_network(ho["subnet"])
        b_ip, x_ip = net[0], net[1]
        border["handoffs"].append({"tenant": ho["tenant"], "vlan": ho["vlan"],
                                   "port": bport, "subif": f"{bport}.{ho['vlan']}",
                                   "ip": f"{b_ip}/31", "peer_ip": str(x_ip),
                                   "peer_asn": ext["asn"], "peer": ext["name"],
                                   "subnet": str(net)})
        ext["handoffs"].append({"tenant": ho["tenant"], "vlan": ho["vlan"],
                                "port": xport, "subif": f"{xport}.{ho['vlan']}",
                                "ip": f"{x_ip}/31", "peer_ip": str(b_ip),
                                "peer_asn": border["asn"], "peer": border["name"],
                                "subnet": str(net)})
        ext["neighbors"].append({"ip": str(b_ip), "asn": border["asn"],
                                 "name": f"{border['name']}-{ho['tenant']}"})
    links.append({"a": border["name"], "a_port": bport, "b": ext["name"], "b_port": xport,
                  "subnet": ", ".join(h["subnet"] for h in ext_raw["handoffs"]),
                  "type": "external", "a_ip": None, "b_ip": None})
    nodes[ext["name"]] = ext

    # ---- management addressing ----------------------------------------------
    mgmt = ipaddress.ip_network(f["pools"]["mgmt"])
    order = [*nodes.values(), *hosts]
    for idx, n in enumerate(order):
        n["mgmt_ip"] = str(mgmt.network_address + 11 + idx)

    model = {
        "fabric": f,
        "physical": phys,
        "spines": [nodes[s["name"]] for s in spines_raw],
        "leaves": [nodes[l["name"]] for l in leaves_raw],
        "external": ext,
        "routers": list(nodes.values()),
        "hosts": hosts,
        "tenants": tenants,
        "links": links,
        "rt_admin": f["rt_admin"],
    }
    model["ping_matrix"] = ping_matrix(model)
    return model


def ping_matrix(model: dict) -> list[dict]:
    """Expected reachability: same tenant = reachable, different tenant = isolated,
    every host reaches every external prefix (through the border leaf)."""
    out = []
    hosts = model["hosts"]
    for a in hosts:
        for b in hosts:
            if a is b:
                continue
            same = a["tenant"] == b["tenant"]
            if not same:
                path = "isolated (different VRF)"
            elif a["vlan"] == b["vlan"]:
                path = f"L2VNI bridged (VLAN {a['vlan']})"
            else:
                path = "L3VNI routed (symmetric IRB)"
            out.append({"src": a["name"], "dst": b["name"], "dst_ip": b["ip"].split("/")[0],
                        "expect": same, "path": path})
        for p in model["external"]["prefixes"]:
            out.append({"src": a["name"], "dst": model["external"]["name"],
                        "dst_ip": p.split("/")[0], "expect": True,
                        "path": f"type-5 via {model['external']['handoffs'][0]['peer']}"})
    return out


def _validate_input(raw: dict) -> None:
    errs = []
    names = [n["name"] for n in raw["spines"] + raw["leaves"] + raw["hosts"]]
    names.append(raw["external"]["name"])
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        errs.append(f"duplicate node names: {sorted(dup)}")

    spine_asns = {s["asn"] for s in raw["spines"]}
    if len(spine_asns) != 1:
        errs.append("RFC 7938 design: all spines must share one ASN")
    leaf_asns = [l["asn"] for l in raw["leaves"]]
    if len(set(leaf_asns)) != len(leaf_asns):
        errs.append("every leaf needs a unique ASN")
    if spine_asns & set(leaf_asns):
        errs.append("leaf ASN collides with the spine ASN")
    if raw["external"]["asn"] in spine_asns | set(leaf_asns):
        errs.append("external ASN collides with a fabric ASN")

    vnis, vlans = [], []
    for t in raw["tenants"]:
        vnis.append(t["l3vni"])
        for v in t["vlans"]:
            vnis.append(v["vni"])
            vlans.append(v["id"])
            gw = ipaddress.ip_address(v["gateway"])
            if gw not in ipaddress.ip_network(v["subnet"]):
                errs.append(f"VLAN {v['id']} gateway {gw} not in {v['subnet']}")
    if len(set(vnis)) != len(vnis):
        errs.append("VNIs must be unique")
    if len(set(vlans)) != len(vlans):
        errs.append("VLAN IDs must be unique fabric-wide")

    leaf_names = {l["name"] for l in raw["leaves"]}
    server_leaves = {l["name"] for l in raw["leaves"] if l.get("role", "server") == "server"}
    vlan_tenant = {v["id"]: t["name"] for t in raw["tenants"] for v in t["vlans"]}
    for h in raw["hosts"]:
        if h["vlan"] not in vlan_tenant:
            errs.append(f"{h['name']}: unknown VLAN {h['vlan']}")
        elif vlan_tenant[h["vlan"]] != h["tenant"]:
            errs.append(f"{h['name']}: VLAN {h['vlan']} is not in tenant {h['tenant']}")
        for a in h["attach"]:
            if a not in server_leaves:
                errs.append(f"{h['name']}: attach target {a} is not a server leaf")
        if len(h["attach"]) > 2:
            errs.append(f"{h['name']}: ESI pairs are limited to 2 leaves in this lab")
        if len(h["attach"]) == 2 and "esi" not in h:
            errs.append(f"{h['name']}: dual-homed host needs an esi block")
    if raw["external"]["border"] not in leaf_names:
        errs.append("external.border must be a leaf")
    if errs:
        raise FabricError("; ".join(errs))
