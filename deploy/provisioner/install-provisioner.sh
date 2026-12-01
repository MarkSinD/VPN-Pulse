#!/bin/sh
set -eu

usage() { echo "usage: $0 --public-key 'ssh-ed25519 …' --kind awg-host|awg-docker|xray-reality --config PATH [--clients-table PATH] [--interface NAME] [--container NAME] [--awg-bin /usr/bin/awg] [--managed-subnet CIDR] [--inbound-tag TAG] [--api-address HOST:PORT] [--xray-config PATH --xray-tags TAG,TAG [--xray-flow TAG=FLOW]] [--remove-xray] [--enable-writes] [--dry-run]" >&2; exit 2; }
kind= config= clients= iface=awg0 container= public_key= writes=false dry=false inbound_tag=vless-reality api_address=127.0.0.1:10085
awg_bin= subnet= xray_config= xray_tags= xray_flow= remove_xray=false
while [ "$#" -gt 0 ]; do
  case "$1" in
    --kind) kind=${2-}; shift 2;; --config) config=${2-}; shift 2;;
    --clients-table) clients=${2-}; shift 2;; --interface) iface=${2-}; shift 2;;
    --container) container=${2-}; shift 2;; --public-key) public_key=${2-}; shift 2;;
    --awg-bin) awg_bin=${2-}; shift 2;; --managed-subnet) subnet=${2-}; shift 2;;
    --inbound-tag) inbound_tag=${2-}; shift 2;; --api-address) api_address=${2-}; shift 2;;
    --xray-config) xray_config=${2-}; shift 2;; --xray-tags) xray_tags=${2-}; shift 2;;
    --xray-flow) xray_flow=${2-}; shift 2;; --remove-xray) remove_xray=true; shift;;
    --enable-writes) writes=true; shift;; --dry-run) dry=true; shift;; *) usage;;
  esac
done
[ "$kind" = awg-host ] || [ "$kind" = awg-docker ] || [ "$kind" = xray-reality ] || usage
[ -n "$config" ] && [ -n "$public_key" ] || usage
printf '%s' "$iface$container" | grep -Eq '^[A-Za-z0-9_.-]+$' || usage
printf '%s' "$inbound_tag" | grep -Eq '^[A-Za-z0-9_.-]+$' || usage
printf '%s' "$api_address" | grep -Eq '^127[.]0[.]0[.]1:[0-9]{2,5}$' || usage
printf '%s' "$public_key" | grep -Eq '^ssh-(ed25519|rsa) [A-Za-z0-9+/=]+( .*)?$' || usage
[ "$kind" != awg-docker ] || [ -n "$container" ] || usage
# --awg-bin is the host binary; awg-docker runs awg inside the container.
[ -z "$awg_bin" ] || { [ "$kind" = awg-host ] && printf '%s' "$awg_bin" | grep -Eq '^/[A-Za-z0-9_./-]+$'; } || usage
[ -z "$subnet" ] || printf '%s' "$subnet" | grep -Eq '^[0-9]{1,3}([.][0-9]{1,3}){3}/[0-9]{1,2}$' || usage
# Per-device Xray clients beside the AWG peers of an awg-host (both inbounds of one Xray).
[ -z "$xray_config$xray_tags$xray_flow" ] || { [ "$kind" = awg-host ] && [ -n "$xray_config" ] && [ -n "$xray_tags" ] && [ "$remove_xray" = false ]; } || usage
[ -z "$xray_config" ] || printf '%s' "$xray_config" | grep -Eq '^/[A-Za-z0-9_./-]+$' || usage
[ -z "$xray_tags" ] || printf '%s' "$xray_tags" | grep -Eq '^[A-Za-z0-9_.-]+(,[A-Za-z0-9_.-]+)*$' || usage
[ -z "$xray_flow" ] || printf '%s' "$xray_flow" | grep -Eq '^[A-Za-z0-9_.-]+=[a-z0-9-]+$' || usage
root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
module="$root/src/vpnpulse/provisioner.py"
[ -f "$module" ] || { echo "run from the VPN Pulse source tree" >&2; exit 2; }
# The helper always reads this path; the override exists only for dry-run tests.
target=/etc/vpn-pulse-provisioner/config.json
if [ -n "${VPN_PULSE_PROVISIONER_CONFIG-}" ]; then
  [ "$dry" = true ] || { echo "VPN_PULSE_PROVISIONER_CONFIG is accepted only with --dry-run" >&2; exit 2; }
  target=$VPN_PULSE_PROVISIONER_CONFIG
fi
python=${PYTHON:-python3}
# --awg-bin and --managed-subnet, when omitted, keep their values from the previous installation.
resolved=$(TARGET=$target KIND=$kind AWG_BIN=$awg_bin SUBNET=$subnet DRY=$dry XRAY_CONFIG=$xray_config REMOVE_XRAY=$remove_xray "$python" - <<'PY'
import ipaddress, json, os, sys
previous = {}
if os.path.exists(os.environ["TARGET"]):
    try:
        with open(os.environ["TARGET"], encoding="utf-8") as source:
            previous = json.load(source)
    except (OSError, ValueError):
        # A non-root dry run cannot read the 0600 file; explicit options need nothing from it.
        kind = os.environ["KIND"]
        missing = (kind == "awg-host" and not os.environ["AWG_BIN"]) or (kind != "xray-reality" and not os.environ["SUBNET"])
        if os.environ["DRY"] != "true" and missing:
            sys.exit("previous configuration is unreadable; pass --awg-bin and --managed-subnet explicitly")
        print("previous configuration unreadable; showing given values or defaults", file=sys.stderr)
        previous = {}
awg = os.environ["AWG_BIN"]
old = (previous.get("live_command") or [""])[0] if previous.get("kind") == "awg-host" else ""
awg = awg or (old if old.startswith("/") else "") or "/usr/bin/awg"
subnet = os.environ["SUBNET"] or previous.get("managed_subnet") or ""
if subnet:
    try:
        subnet = str(ipaddress.IPv4Network(subnet))
    except ValueError:
        sys.exit("--managed-subnet must be an IPv4 network such as 10.8.1.0/24")
print(awg)
print(subnet)
# The Xray block (per-device clients) survives a reinstall that does not mention it: losing it
# silently would make every removal fail and leave clients of banned members live.
if os.environ["XRAY_CONFIG"]:
    print("new")
elif os.environ["REMOVE_XRAY"] == "true" or os.environ["KIND"] != "awg-host" or not previous.get("xray"):
    print("none")
else:
    print("keep")
PY
)
awg_bin=$(printf '%s\n' "$resolved" | sed -n 1p)
subnet=$(printf '%s\n' "$resolved" | sed -n 2p)
xray_state=$(printf '%s\n' "$resolved" | sed -n 3p)
if [ "$kind" = awg-host ] && [ ! -f "$awg_bin" ]; then
  echo "awg binary not found: $awg_bin (pass --awg-bin)" >&2; exit 2
fi
live="$awg_bin,set,$iface"
inspect="$awg_bin,show,$iface,dump"
if [ "$kind" = awg-docker ]; then
  live="/usr/bin/docker,exec,$container,awg,set,$iface"
  inspect="/usr/bin/docker,exec,$container,awg,show,$iface,dump"
fi
if [ "$dry" = true ]; then
  echo "would install dedicated forced-command user; kind=$kind; writes=$writes; awg_bin=$awg_bin; managed_subnet=${subnet:-none}; xray=$xray_state"
  exit 0
fi
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 2; }
id vpnpulse-provisioner >/dev/null 2>&1 || useradd --create-home --shell /bin/sh vpnpulse-provisioner
install -d -m 0755 /usr/local/lib/vpn-pulse-provisioner "$(dirname -- "$target")"
install -m 0644 "$module" /usr/local/lib/vpn-pulse-provisioner/provisioner.py
cat >/usr/local/bin/vpn-pulse-provisioner-root <<'PY'
#!/usr/bin/env python3
import json,os,sys
sys.path.insert(0,"/usr/local/lib/vpn-pulse-provisioner")
from provisioner import ProvisionerError, forced_command
try:
    print(json.dumps(forced_command(sys.argv[1] if len(sys.argv)>1 else os.environ.get("SSH_ORIGINAL_COMMAND","")),separators=(",",":")))
except (ProvisionerError,OSError,ValueError,KeyError) as error:
    print(json.dumps({"ok":False,"error":type(error).__name__},separators=(",",":")))
    raise SystemExit(2)
PY
chmod 0755 /usr/local/bin/vpn-pulse-provisioner-root
cat >/usr/local/bin/vpn-pulse-provisioner-ssh <<'SH'
#!/bin/sh
[ "${SSH_ORIGINAL_COMMAND-}" = vpn-pulse-provisioner ] || exit 2
exec sudo -n /usr/local/bin/vpn-pulse-provisioner-root "$SSH_ORIGINAL_COMMAND"
SH
chmod 0755 /usr/local/bin/vpn-pulse-provisioner-ssh
printf '%s\n' 'vpnpulse-provisioner ALL=(root) NOPASSWD: /usr/local/bin/vpn-pulse-provisioner-root vpn-pulse-provisioner' >/etc/sudoers.d/vpn-pulse-provisioner
chmod 0440 /etc/sudoers.d/vpn-pulse-provisioner
visudo -cf /etc/sudoers.d/vpn-pulse-provisioner >/dev/null
home=$(getent passwd vpnpulse-provisioner | cut -d: -f6)
install -d -o vpnpulse-provisioner -g vpnpulse-provisioner -m 0700 "$home/.ssh"
printf 'restrict,command="/usr/local/bin/vpn-pulse-provisioner-ssh" %s\n' "$public_key" >"$home/.ssh/authorized_keys"
chown vpnpulse-provisioner:vpnpulse-provisioner "$home/.ssh/authorized_keys"
chmod 0600 "$home/.ssh/authorized_keys"
TARGET=$target KIND=$kind CONFIG=$config CLIENTS=$clients IFACE=$iface CONTAINER=$container WRITES=$writes LIVE=$live INSPECT=$inspect SUBNET=$subnet INBOUND_TAG=$inbound_tag API_ADDRESS=$api_address XRAY_CONFIG=$xray_config XRAY_TAGS=$xray_tags XRAY_FLOW=$xray_flow XRAY_STATE=$xray_state "$python" - <<'PY'
import json,os
previous={}
try:
    previous=json.load(open(os.environ["TARGET"],encoding="utf-8"))
except (OSError,ValueError):
    pass
live=os.environ["LIVE"].split(",")
kind=os.environ["KIND"]
value={"kind":kind,"persistent_config":os.environ["CONFIG"],"writes_enabled":os.environ["WRITES"]=="true"}
if kind=="xray-reality":
    xray="/usr/local/bin/xray"
    server="--server="+os.environ["API_ADDRESS"]
    value.update({"inbound_tag":os.environ["INBOUND_TAG"],"flow":"xtls-rprx-vision",
                  "test_command":[xray,"run","-test","-config"],
                  "api_add_command":[xray,"api","adu",server],
                  "api_remove_command":[xray,"api","rmu",server]})
else:
    value.update({"live_command":live,"inspect_command":os.environ["INSPECT"].split(",")})
    if os.environ.get("SUBNET"): value["managed_subnet"]=os.environ["SUBNET"]
    if os.environ.get("XRAY_CONFIG"):
        xray="/usr/local/bin/xray"
        server="--server="+os.environ["API_ADDRESS"]
        tag,_,flow=os.environ.get("XRAY_FLOW","").partition("=")
        value["xray"]={"persistent_config":os.environ["XRAY_CONFIG"],"inbound_tags":os.environ["XRAY_TAGS"].split(","),
                       "flows":{tag:flow} if flow else {},
                       "test_command":[xray,"run","-test","-config"],
                       "api_add_command":[xray,"api","adu",server],
                       "api_remove_command":[xray,"api","rmu",server],
                       "api_users_command":[xray,"api","inbounduser",server]}
    elif os.environ.get("XRAY_STATE")=="keep" and isinstance(previous.get("xray"),dict):
        value["xray"]=previous["xray"]
if os.environ.get("CLIENTS"): value["clients_table"]=os.environ["CLIENTS"]
if os.environ.get("CONTAINER"): value["container"]=os.environ["CONTAINER"]
fd=os.open(os.environ["TARGET"]+".tmp",os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
with os.fdopen(fd,"w",encoding="utf-8") as target: target.write(json.dumps(value,indent=2)+"\n")
os.replace(os.environ["TARGET"]+".tmp",os.environ["TARGET"])
PY
chmod 0600 "$target"
echo "installed; writes_enabled=$writes; awg_bin=$awg_bin; managed_subnet=${subnet:-none}; xray=$xray_state"
