#!/usr/bin/env bash
# Convenience wrapper. Run from the repo root inside WSL2/Linux.
#   ./scripts/lab.sh up        generate configs, deploy, validate
#   ./scripts/lab.sh validate  re-run the health checks
#   ./scripts/lab.sh cli leaf1 open vtysh on a node
#   ./scripts/lab.sh down      destroy the lab
set -euo pipefail
cd "$(dirname "$0")/.."
TOPO=clab/dcfabric.clab.yml
PY=${PY:-python3}

case "${1:-}" in
  up)
    $PY -m fabricgen
    sudo containerlab deploy -t "$TOPO" --reconfigure
    sudo "$PY" scripts/validate.py
    ;;
  validate) sudo "$PY" scripts/validate.py "${@:2}" ;;
  cli)      sudo docker exec -it "clab-dcfabric-${2:?node name}" vtysh ;;
  sh)       sudo docker exec -it "clab-dcfabric-${2:?node name}" sh ;;
  down)     sudo containerlab destroy -t "$TOPO" --cleanup ;;
  graph)    sudo containerlab graph -t "$TOPO" ;;
  *) sed -n '2,7p' "$0"; exit 1 ;;
esac
