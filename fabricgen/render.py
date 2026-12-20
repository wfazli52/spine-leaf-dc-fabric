"""Render the fabric model through the Jinja2 templates into files."""
from __future__ import annotations

import ipaddress
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), undefined=StrictUndefined,
                      trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True)
    env.filters["ip"] = lambda cidr: cidr.split("/")[0]
    env.filters["prefixlen"] = lambda cidr: cidr.split("/")[1]
    env.filters["gw_cidr"] = lambda v: f"{v['gateway']}/{ipaddress.ip_network(v['subnet']).prefixlen}"
    return env


def render_all(model: dict) -> dict[str, str]:
    """Return {relative_path: content} for every generated file."""
    env = _env()
    out: dict[str, str] = {}
    ctx = {"m": model, "f": model["fabric"]}

    for r in model["routers"]:
        base = f"clab/configs/{r['name']}"
        out[f"{base}/frr.conf"] = env.get_template("frr.conf.j2").render(**ctx, n=r)
        out[f"{base}/setup.sh"] = env.get_template("setup.sh.j2").render(**ctx, n=r)
        out[f"{base}/daemons"] = env.get_template("daemons.j2").render(**ctx, n=r)
        out[f"{base}/vtysh.conf"] = env.get_template("vtysh.conf.j2").render(**ctx, n=r)
    for h in model["hosts"]:
        out[f"clab/configs/{h['name']}/setup.sh"] = env.get_template("host.sh.j2").render(**ctx, n=h)

    out[f"clab/{model['fabric']['name']}.clab.yml"] = env.get_template("topology.clab.yml.j2").render(**ctx)
    out["docs/ip-plan.md"] = env.get_template("ip-plan.md.j2").render(**ctx)
    out["docs/cabling-matrix.md"] = env.get_template("cabling-matrix.md.j2").render(**ctx)
    out["docs/topology.md"] = env.get_template("topology.md.j2").render(**ctx)
    return out


def write(files: dict[str, str], root: Path) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        # newline="\n": configs are consumed inside Linux containers.
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)


def stale(files: dict[str, str], root: Path) -> list[str]:
    """Paths whose on-disk content differs from a fresh render."""
    bad = []
    for rel, content in files.items():
        p = root / rel
        if not p.exists() or p.read_text(encoding="utf-8") != content:
            bad.append(rel)
    return bad
