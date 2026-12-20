# Running the lab on Windows (WSL2 + Docker + containerlab)

containerlab runs on Linux. On Windows 11 you run it inside **WSL2** (a real
Linux kernel in a lightweight VM). The generator and the unit tests run on
plain Windows Python too; only the live lab needs WSL2.

Resources: the lab is 12 containers (7 FRR routers, 5 hosts) and uses about
2-3 GB of RAM. Give WSL at least 6 GB.

## 1. Install WSL2 and Ubuntu (once, needs admin + reboot)

In an **administrator** PowerShell:

```powershell
wsl --install -d Ubuntu-24.04
```

Reboot, open "Ubuntu" from the Start menu and create your Linux user.

Optional: cap or raise WSL memory with `%UserProfile%\.wslconfig`:

```ini
[wsl2]
memory=8GB
processors=4
```

Then run `wsl --shutdown` and reopen Ubuntu.

## 2. Install Docker Engine inside Ubuntu

Docker Engine directly in WSL is the simplest option for containerlab.
(Docker Desktop with "WSL integration" also works; skip this step if you use it.)

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
# systemd is on by default in current Ubuntu WSL images; if `systemctl` fails,
# add "[boot]\nsystemd=true" to /etc/wsl.conf and `wsl --shutdown` from Windows
sudo systemctl enable --now docker
docker run --rm hello-world
```

## 3. Install containerlab

```bash
bash -c "$(curl -sL https://get.containerlab.dev)"
containerlab version
```

## 4. Check the kernel features the lab uses

The WSL2 kernel needs VXLAN, VRF and bonding (all present in current WSL kernels):

```bash
uname -r
zcat /proc/config.gz | grep -E 'CONFIG_VXLAN=|CONFIG_NET_VRF=|CONFIG_BONDING='
```

Each line should end in `=y` or `=m`. If one is missing, run `wsl --update`
from Windows to get a newer kernel.

## 5. Get the repo into the Linux filesystem

Work under `~` inside WSL, not under `/mnt/c/...`: bind mounts from the Windows
drive are slow and can carry Windows line endings.

```bash
cd ~
git clone https://github.com/<you>/spine-leaf-dc-fabric.git
cd spine-leaf-dc-fabric
sudo apt-get install -y python3-venv
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

(Without a GitHub remote yet: `cp -r /mnt/c/Users/<you>/Documents/ccna-portfolio/spine-leaf-dc-fabric ~/`.)

## 6. Generate, test, deploy, validate

```bash
python -m fabricgen            # render configs from fabric.yml
python -m pytest -q            # offline tests
sudo containerlab deploy -t clab/dcfabric.clab.yml
sudo .venv/bin/python scripts/validate.py
```

`validate.py` waits up to 120 s for BGP to converge, then prints PASS/FAIL for
every session, ECMP path, VNI, EVPN route type and ping, and exits non-zero on
any failure. `./scripts/lab.sh up` does generate + deploy + validate in one go.

## 7. Poke around

```bash
sudo docker exec -it clab-dcfabric-leaf1 vtysh
  show bgp summary
  show bgp l2vpn evpn summary
  show evpn vni
  show evpn mac vni 10010
  show bgp l2vpn evpn route type prefix
  show evpn es detail
  show ip route vrf RED
sudo docker exec -it clab-dcfabric-host1 ping 10.10.20.13
sudo docker exec -it clab-dcfabric-host1 traceroute 192.0.2.1
```

Failure test: shut a spine and watch ECMP shrink, then pings still work:

```bash
sudo docker exec clab-dcfabric-leaf1 vtysh -c 'show ip route 10.0.0.13/32'
sudo docker stop clab-dcfabric-spine1
sudo docker exec clab-dcfabric-leaf1 vtysh -c 'show ip route 10.0.0.13/32'
sudo docker exec clab-dcfabric-host1 ping -c 3 10.10.10.12
sudo docker start clab-dcfabric-spine1
```

ESI-LAG test: take down one of host1's two links and keep pinging:

```bash
sudo docker exec clab-dcfabric-leaf1 ip link set eth3 down
sudo docker exec clab-dcfabric-host1 ping -c 3 10.10.10.12
sudo docker exec clab-dcfabric-leaf1 ip link set eth3 up
```

## 8. Tear down

```bash
sudo containerlab destroy -t clab/dcfabric.clab.yml --cleanup
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `permission denied ... docker.sock` | Use `sudo`, or log out and back in after `usermod -aG docker` |
| `exec: sh /setup.sh` failed with `\r` errors | The repo was checked out with CRLF. Clone inside WSL; `.gitattributes` forces LF |
| BGP stuck in `Active` | `docker exec clab-dcfabric-leaf1 ip -br addr` (are the /31s there?), then `vtysh -c 'show bgp summary'` on both ends |
| VNIs missing in `show evpn vni` | The setup script did not finish: `docker logs clab-dcfabric-leaf1` and re-run `containerlab deploy --reconfigure` |
| Hosts cannot reach the gateway | `docker exec clab-dcfabric-leaf1 bridge link` should show the access port or bond in `br<vlan>` |
| Out of memory / containers killed | Raise `memory=` in `.wslconfig` |
