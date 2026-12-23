"""Builder templates for NOSes and tools that need more than one config file.

    cumulus_cvx   Cumulus Linux: addresses in /etc/network/interfaces, routing in FRR
    sonic-vs      SONiC virtual switch: ports and addresses in CONFIG_DB, routing in FRR
    gobgp         GoBGP daemon: gobgp.toml; the image has no shell and no `ip`
    snort         Snort 3: sits on a link as an inline IPS

extras(node, opts, lab) returns what a node adds to the topology file and the
files that go with it. Everything a node needs after `docker start` is either in
its files or in its exec: / stages: lines, so a stopped node comes back the same.
"""
import ipaddress
import json
import os
import re

LAB = "/lab"            # where a node's own files appear inside the container


def sonic_port(n):
    """Data port N (from 1) of docker-sonic-vs: 32 x 40G, four lanes each."""
    return "Ethernet%d" % (4 * (n - 1))


# -- Cumulus Linux ---------------------------------------------------------

CUMULUS_START = """#!/bin/bash
# Containerlab adds the swp ports after the container has booted, so bring the
# interfaces up (again) and restart routing once systemd is ready.
for i in $(seq 1 60); do
  systemctl is-active -q multi-user.target && break
  sleep 1
done
for p in $(awk '$1=="auto" && $2 ~ /^swp/ {print $2}' /etc/network/interfaces); do
  for i in $(seq 1 30); do [ -e /sys/class/net/$p ] && break; sleep 1; done
done
ifreload -a
systemctl restart frr
"""


def cumulus_interfaces(node, opts):
    L = ["# Cumulus Linux interfaces - apply changes with: ifreload -a", "",
         "auto lo", "iface lo inet loopback"]
    if node["loopback"]:
        L.append("    address %s/32" % node["loopback"])
    L.append("")
    if node["mgmt_ip"]:
        L += ["auto mgmt", "iface mgmt", "    address 127.0.0.1/8", "    vrf-table auto", "",
              "auto eth0", "iface eth0",
              "    address %s/%d" % (node["mgmt_ip"], node["mgmt_prefix"]),
              "    gateway %s" % node["mgmt_gw"], "    vrf mgmt", ""]
    for i in node["ifaces"]:
        L += ["auto %s" % i["name"], "iface %s" % i["name"], "    alias to %s" % i["peer"],
              "    address %s/%d" % (i["ip"], i["prefix"]), "    mtu %d" % opts["mtu"], ""]
    return "\n".join(L)


# -- SONiC -----------------------------------------------------------------

SONIC_START = """#!/bin/bash
# The container's main process. Containerlab starts supervisord itself on a
# deploy; after a plain `docker start` nobody does, so this script does then.
# `start.sh reload`: a restarted neighbour brought a new link, but the switch
# process still holds the old one. Start everything again with the running config.
exec >>/var/log/lab-start.log 2>&1
db=/lab/config_db.json frr=
if [ "$1" = reload ]; then
  sonic-cfggen -d --print-data >/tmp/running_db.json && [ -s /tmp/running_db.json ] && db=/tmp/running_db.json
  vtysh -c "show running-config" | sed -n '/^frr version/,$p' >/tmp/running_frr.conf && [ -s /tmp/running_frr.conf ] && frr=/tmp/running_frr.conf
  supervisorctl shutdown
  for i in $(seq 1 30); do pgrep -f bin/supervisord >/dev/null || break; sleep 1; done
  pkill -x isisd; pkill -x ospfd; pkill -x syncd; sleep 1
  again=1
else
  again=; [ -e /var/lib/lab-started ] && again=1
  touch /var/lib/lab-started
fi
ports=$(python3 -c 'import json;print(" ".join(k for k,v in json.load(open("'$db'")).get("PORT",{}).items() if v.get("admin_status")=="up"))')
setup() {
  if [ -n "$again" ]; then
    for p in $ports; do
      e=eth$(( ${p#Ethernet} / 4 + 1 ))
      for i in $(seq 1 60); do [ -e /sys/class/net/$e ] && break; [ "$1" = reload ] && break; sleep 1; done
      [ -e /sys/class/net/$e ] || continue
      ip link set arp off dev $e; sysctl -qw net.ipv6.conf.$e.disable_ipv6=1
    done
    rm -f /var/run/supervisor.sock /var/run/supervisord.pid /var/run/redis/*.pid /var/run/frr/*.pid
    setsid supervisord </dev/null &
  fi
  # a port exists once the switch process has created it
  for p in $ports; do
    for i in $(seq 1 120); do [ -e /sys/class/net/$p ] && break; sleep 1; done
  done
  for i in $(seq 1 60); do supervisorctl status staticd | grep -q RUNNING && break; sleep 1; done
  sonic-cfggen -j $db --write-to-db
  hostname "$(python3 -c 'import json;print(json.load(open("'$db'"))["DEVICE_METADATA"]["localhost"]["hostname"])')"
  supervisorctl start bgpd
  # the image starts bgpd only; the IGPs are there but not under supervisord
  for d in isisd ospfd; do
    { [ "$1" != reload ] && pgrep -x $d >/dev/null; } || /usr/lib/frr/$d -d -A 127.0.0.1
  done
  sleep 2
  if [ -n "$frr" ]; then vtysh -f $frr; else vtysh -b; fi
  echo "lab config applied"
}
if [ "$1" = reload ]; then setup reload; exit; fi
setup &
# stay as the first process: collect the ones that end, and stop at once
trap 'exit 0' TERM
while :; do sleep 3600 & wait $!; done
"""


def sonic_config_db(node, opts):
    db = {"DEVICE_METADATA": {"localhost": {"hostname": node["name"]}},
          "PORT": {}, "INTERFACE": {}}
    if node["loopback"]:
        db["LOOPBACK_INTERFACE"] = {"Loopback0": {}, "Loopback0|%s/32" % node["loopback"]: {}}
    for i in node["ifaces"]:
        db["PORT"][i["name"]] = {"admin_status": "up", "mtu": str(opts["mtu"]),
                                 "description": "to %s" % i["peer"]}
        db["INTERFACE"][i["name"]] = {}
        db["INTERFACE"]["%s|%s/%d" % (i["name"], i["ip"], i["prefix"])] = {}
    return json.dumps(db, indent=2) + "\n"


# -- GoBGP -----------------------------------------------------------------

def gobgp_conf(node):
    b = node.get("bgp") or {}
    L = ["# GoBGP: a BGP daemon without a dataplane - it learns and reflects routes,",
         "# but does not install them in the kernel.",
         "[global.config]", "  as = %d" % (b.get("asn") or node.get("asn") or 65000),
         '  router-id = "%s"' % (node["loopback"] or node["mgmt_ip"] or "10.255.255.1"), ""]
    afs = [a for a, on in (("ipv4-unicast", b.get("af_ipv4")),
                           ("l3vpn-ipv4-unicast", b.get("af_vpnv4"))) if on]

    def neighbor(ip, asn, what, local, client, families):
        L.extend(["# %s" % what, "[[neighbors]]", "  [neighbors.config]",
                  '    neighbor-address = "%s"' % ip, "    peer-as = %d" % asn])
        L.extend(["  [neighbors.timers.config]", "    connect-retry = 10", "    idle-hold-time-after-reset = 5"])
        if local:
            L.extend(["  [neighbors.transport.config]", '    local-address = "%s"' % local])
        if client:
            L.extend(["  [neighbors.route-reflector.config]", "    route-reflector-client = true",
                      '    route-reflector-cluster-id = "%s"' % node["loopback"]])
        for af in families:
            L.extend(["  [[neighbors.afi-safis]]", "    [neighbors.afi-safis.config]",
                      '      afi-safi-name = "%s"' % af])
        L.append("")

    for n in b.get("ibgp") or []:
        neighbor(n["ip"], b["asn"], "iBGP %s" % n["peer"], node.get("bgp_addr"), n["rr_client"], afs)
    for e in b.get("ebgp") or []:
        local = next((i["ip"] for i in node["ifaces"] if i["peer_ip"] == e["ip"]), None)
        neighbor(e["ip"], e["asn"], "eBGP %s" % e["peer"], local, False, ["ipv4-unicast"])
    return "\n".join(L)


def gobgp_exec(node):
    """GoBGP takes routes to originate only at run time."""
    out = []
    for net, mask in (node.get("bgp") or {}).get("networks") or []:
        out.append("gobgp global rib add -a ipv4 %s/%d" % (net, _plen(mask)))
    return out


def _plen(mask):
    return sum(bin(int(x)).count("1") for x in mask.split("."))


# -- Snort -----------------------------------------------------------------

SNORT_LUA = """-- Snort 3 configuration of this node. It loads the defaults that ship with the
-- image; what follows here overrides them.
include(SNORT_ETC .. '/snort.lua')

ips =
{
    enable_builtin_rules = false,
    variables = default_variables,
    -- your own rules, then the community rules that come with the image
    rules = [[
        include /lab/local.rules
    ]] .. COMMUNITY_RULES
}

alert_fast = { file = true }
"""

SNORT_RULES = """# Rules of this Snort node. Save the file and Snort reloads it by itself.
#
#   alert  report the packet and let it through
#   drop   report it and block it (only with two links, when Snort is inline)

alert icmp any any -> any any (msg:"LAB ping seen"; itype:8; sid:1000001; rev:1;)

# block telnet:
# drop tcp any any -> any 23 (msg:"LAB telnet blocked"; sid:1000002; rev:1;)
"""

SNORT_START = r'''#!/usr/bin/env python3
"""Runs Snort 3 on this node's links.

two links (eth1, eth2)   inline IPS: a wire between both neighbours, on which
                         `drop` rules really block. Nothing passes while Snort
                         is not running.
one link                 passive sensor on eth1

Linux neighbours hand over packets that are not finished yet (no checksum, up to
64 KB in one piece) because a virtual link does not need that. Snort would pass
them on like that and the far end drops them. So each port is bridged to a veth
with offloads switched off, where the kernel finishes the packets first:

    eth1 - br1 - w1 = s1 [Snort] s2 = w2 - br2 - eth2
"""
import ctypes, fcntl, os, shutil, signal, socket, struct, subprocess, sys, time

LAB, LOG = "/lab", "/var/log/snort"
SIOCBRADDBR, SIOCBRADDIF, SIOCETHTOOL = 0x89A0, 0x89A2, 0x8946
SIOCGIFFLAGS, SIOCSIFFLAGS, SIOCSIFMTU = 0x8913, 0x8914, 0x8922
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


def log(msg):
    print("lab: " + msg, flush=True)


def there(ifn):
    return os.path.exists("/sys/class/net/" + ifn)


def put(path, value):
    try:
        with open(path, "w") as fh:
            fh.write(str(value))
    except OSError:
        pass


def veth(a, b):
    def attr(t, data):
        n = 4 + len(data)
        return struct.pack("=HH", n, t) + data + b"\0" * (-n % 4)
    ifinfo = struct.pack("=BxHiII", 0, 0, 0, 0, 0)
    peer = attr(1, ifinfo + attr(3, b.encode() + b"\0"))                # VETH_INFO_PEER
    body = ifinfo + attr(3, a.encode() + b"\0") + attr(18, attr(1, b"veth\0") + attr(2, peer))
    msg = struct.pack("=IHHII", 16 + len(body), 16, 0x1 | 0x4 | 0x200 | 0x400, 1, 0) + body
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as nl:
        nl.bind((0, 0))
        nl.send(msg)
        err = struct.unpack("=i", nl.recv(4096)[16:20])[0]
    if err:
        raise OSError(-err, "veth %s: %s" % (a, os.strerror(-err)))


def up(ifn, mtu=None):
    put("/proc/sys/net/ipv6/conf/%s/disable_ipv6" % ifn, 1)
    if mtu:
        fcntl.ioctl(sock, SIOCSIFMTU, struct.pack("16si20x", ifn.encode(), mtu))
    fl = struct.unpack("16sh", fcntl.ioctl(sock, SIOCGIFFLAGS, struct.pack("16sh", ifn.encode(), 0)))[1]
    fcntl.ioctl(sock, SIOCSIFFLAGS, struct.pack("16sh", ifn.encode(), fl | 1 | 0x100))   # up, promisc


def no_offload(ifn):
    for cmd in (0x1F, 0x19, 0x24, 0x17):                 # TSO, SG, GSO, TX checksum -> off
        val = ctypes.create_string_buffer(struct.pack("=II", cmd, 0))
        req = struct.pack("16sP16x", ifn.encode(), ctypes.addressof(val))
        try:
            fcntl.ioctl(sock, SIOCETHTOOL, req)
        except OSError as exc:
            log("%s offload %#x: %s" % (ifn, cmd, exc))


def wire():
    """Build both halves; also puts a port back that a restarted neighbour renewed."""
    for n in "12":
        eth, br, w, s = "eth" + n, "br" + n, "w" + n, "s" + n
        if not there(w):
            veth(w, s)
            no_offload(w)
            no_offload(s)
        if not there(br):
            fcntl.ioctl(sock, SIOCBRADDBR, br.encode() + b"\0")
            put("/sys/class/net/%s/bridge/multicast_snooping" % br, 0)
            put("/sys/class/net/%s/bridge/group_fwd_mask" % br, 0xFFF8)  # pass LLDP and friends
        ports = [i for i in (eth, w) if there(i)]
        mtu = int(open("/sys/class/net/%s/mtu" % ports[0]).read())
        for i in ports:
            if not os.path.exists("/sys/class/net/%s/brport" % i):
                fcntl.ioctl(sock, SIOCBRADDIF, struct.pack("16si20x", br.encode(), socket.if_nametoindex(i)))
        for i in ports + [s, br]:
            up(i, mtu)


def loose():
    """A port of the inline wire that is not (or no longer) connected to it."""
    return any(there("eth" + n) and not os.path.exists("/sys/class/net/eth%s/brport" % n) for n in "12")


def command(inline):
    exe = shutil.which("snort") or "/home/snorty/snort3/bin/snort"
    top = os.path.dirname(os.path.dirname(os.path.realpath(exe)))
    etc = next((d for d in (top + "/etc/snort", "/usr/local/etc/snort", "/etc/snort")
                if os.path.exists(d + "/snort.lua")), top + "/etc/snort")
    rules = next((f for f in (top + "/etc/rules/snort3-community.rules",
                              "/usr/local/etc/rules/snort3-community.rules") if os.path.exists(f)), None)
    lua = "SNORT_ETC = '%s'\nCOMMUNITY_RULES = [[%s]]\n" % (etc, "\n include %s\n" % rules if rules else "")
    with open("/tmp/lab.lua", "w") as fh:
        fh.write(lua + open(LAB + "/snort.lua").read())
    os.environ["LD_LIBRARY_PATH"] = top + "/lib:" + os.environ.get("LD_LIBRARY_PATH", "")
    cmd = [exe, "-c", "/tmp/lab.lua", "--daq-dir", "/usr/local/lib/daq", "--daq", "afpacket", "-s", "9600",
           "-k", "none", "-l", LOG, "-q"]
    if not os.path.isdir("/usr/local/lib/daq"):
        del cmd[3:5]
    return cmd + (["-Q", "-i", "s1:s2"] if inline else ["-i", "eth1"])


def stamp():
    return [os.path.getmtime(os.path.join(LAB, f)) for f in ("local.rules", "snort.lua")
            if os.path.exists(os.path.join(LAB, f))]


def port_id(ifn):
    try:
        return socket.if_nametoindex(ifn)
    except OSError:
        return 0


def main():
    os.makedirs(LOG, exist_ok=True)
    open(LOG + "/alert_fast.txt", "a").close()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    subprocess.Popen(["tail", "-n", "0", "-F", LOG + "/alert_fast.txt"])      # alerts -> container log
    log("waiting for links")
    while not there("eth1"):
        time.sleep(1)
    for _ in range(10):
        if there("eth2"):
            break
        time.sleep(1)
    proc = seen = on = None             # on: what Snort listens to, "wire" or the id of eth1
    while True:
        try:
            now = "wire" if on == "wire" or there("eth2") else port_id("eth1") or on
            if now == "wire" and (on != "wire" or loose()):
                wire()
            elif now != "wire" and now != on:
                up("eth1")
        except OSError as exc:          # a link that comes or goes right now
            log("links: %s" % exc)
            time.sleep(1)
            continue
        if proc and proc.poll() is not None:
            log("Snort stopped (exit %s) - starting it again" % proc.returncode)
            proc = seen = None
        if stamp() != seen or now != on:
            seen, moved, on = stamp(), now != on, now
            test = subprocess.run(command(on == "wire") + ["-T"], capture_output=True, text=True)
            keep = bool(test.returncode and proc and not moved)
            if test.returncode:
                log("the configuration has errors, %s:\n%s" % (
                    "Snort keeps running with the previous one" if keep else "Snort is not running",
                    "\n".join(l for l in (test.stdout + test.stderr).splitlines() if "ERROR" in l or "FATAL" in l)))
            if proc and not keep:
                proc.terminate()
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                proc = None
            if not test.returncode:
                proc = subprocess.Popen(command(on == "wire"))
                log("Snort is running with the current configuration, "
                    + ("inline between eth1 and eth2" if on == "wire" else "listening on eth1"))
        time.sleep(2)


main()
'''


# -- what a node adds to the lab -------------------------------------------

def host_ip(cmds, lab, name):
    """`ip ...` lines for an image without a shell or ip: containerlab runs them
    on the host, inside the node's network namespace."""
    return [{"command": "ip -n clab-%s-%s %s" % (lab, name, c[3:]), "target": "host", "phase": "on-exit"}
            for c in cmds if c.startswith("ip ")]


def extras(node, opts, lab, addr_cmds=()):
    """({topology key: value}, {file: text}) for one node of these kinds."""
    import builder
    kind, name = node["kind"], node["name"]
    igp = opts.get("igp", "none")
    if kind in ("cumulus_cvx", "sonic-vs"):
        files = {"configs/%s.frr.conf" % name: builder.cfg_frr(node, igp, opts)}
        binds = ["configs/%s.frr.conf:/etc/frr/frr.conf" % name]
        if kind == "cumulus_cvx":
            files.update({"configs/%s.interfaces" % name: cumulus_interfaces(node, opts),
                          "configs/%s.daemons" % name: builder.frr_daemons(node, igp),
                          "configs/%s.start.sh" % name: CUMULUS_START})
            binds += ["configs/%s.interfaces:/etc/network/interfaces" % name,
                      "configs/%s.daemons:/etc/frr/daemons" % name,
                      "configs/%s.start.sh:%s/start.sh:ro" % (name, LAB)]
            return {"binds": binds, "exec": ["bash %s/start.sh" % LAB]}, files
        files.update({"configs/%s.config_db.json" % name: sonic_config_db(node, opts),
                      "configs/%s.start.sh" % name: SONIC_START})
        binds += ["configs/%s.config_db.json:%s/config_db.json" % (name, LAB),
                  "configs/%s.start.sh:%s/start.sh:ro" % (name, LAB)]
        return {"cmd": "%s/start.sh" % LAB, "binds": binds}, files
    if kind == "gobgp":
        top = {"entrypoint": "gobgpd", "cmd": "-f %s/gobgp.toml" % LAB, "user": "root",
               "binds": ["configs/%s.gobgp.toml:%s/gobgp.toml:ro" % (name, LAB)]}
        ip = host_ip(addr_cmds, lab, name)
        if ip:
            top["stages"] = {"create-links": {"exec": ip}}
        if gobgp_exec(node):
            top["exec"] = gobgp_exec(node)
        return top, {"configs/%s.gobgp.toml" % name: gobgp_conf(node)}
    if kind == "snort":
        d = "configs/%s.snort" % name
        top = {"entrypoint": "python3", "cmd": "%s/start.py" % LAB, "user": "root",
               # the directory, not the files: an edited file is a new file
               "binds": ["%s:%s" % (d, LAB)]}
        ip = host_ip(addr_cmds, lab, name)
        if ip:
            top["stages"] = {"create-links": {"exec": ip}}
        return top, {d + "/start.py": SNORT_START, d + "/snort.lua": SNORT_LUA,
                     d + "/local.rules": SNORT_RULES}
    raise ValueError(kind)


KINDS = ("cumulus_cvx", "sonic-vs", "gobgp", "snort")

# What a plain `linux` node really is, by its image (the first two have no login
# or CLI of their own; the map and the terminal treat them specially).
IMAGE_RE = (("gobgp", re.compile(r"(^|/)gobgp")), ("snort", re.compile(r"(^|/)snort3?(:|$)")))


def tool_of(kind, image):
    """gobgp | snort | None for a node as the topology file has it."""
    if kind != "linux":
        return None
    return next((t for t, rx in IMAGE_RE if rx.search(str(image or ""))), None)


def sonic_eth(ifname):
    """Ethernet4 -> eth2: the containerlab port behind a SONiC port."""
    m = re.match(r"^Ethernet(\d+)$", ifname or "")
    return "eth%d" % (int(m.group(1)) // 4 + 1) if m else None


# -- changes to a lab that exists ------------------------------------------

def bare_node(kind, name, image, mgmt_ip, mgmt_net):
    """A node as extras() wants it, for one added to an existing lab: no links
    or addresses yet."""
    import builder
    net = ipaddress.ip_network(mgmt_net, strict=False) if mgmt_ip and mgmt_net else None
    return {"kind": kind, "name": name, "image": image, "meta": builder.KINDS[kind], "loopback": None,
            "ifaces": [], "mgmt_ip": mgmt_ip if net else None, "asn": 65000,
            "mgmt_prefix": net.prefixlen if net else None,
            "mgmt_gw": str(net.network_address + 1) if net else None,
            "run_igp": False, "sid": None, "vrfs": [], "bgp": None}


def _bound(base, binds, target):
    """The lab file bind-mounted at target, or None."""
    for b in binds or []:
        src, _, rest = str(b).partition(":")
        full = os.path.normpath(os.path.join(base, src))
        if rest.split(":")[0] == target and full.startswith(os.path.normpath(base) + os.sep) \
                and os.path.isfile(full):
            return full
    return None


def add_port(base, kind, binds, ifname, addr, peer):
    """Put a new port into the node's own configuration file. True when done.
    The file is rewritten in place: a running container has this very file open."""
    if kind == "cumulus_cvx":
        path = _bound(base, binds, "/etc/network/interfaces")
        if not path:
            return False
        with open(path) as fh:
            text = fh.read()
        if re.search(r"^iface %s\b" % re.escape(ifname), text, re.M):
            return True
        mtu = re.search(r"^iface swp[^\n]*\n(?:[ \t]+[^\n]*\n)*?[ \t]+mtu (\d+)", text, re.M)
        L = ["", "auto %s" % ifname, "iface %s" % ifname, "    alias to %s" % peer]
        if addr:
            L.append("    address %s" % addr)
        L += ["    mtu %s" % (mtu.group(1) if mtu else 1500), ""]
        text = text.rstrip("\n") + "\n" + "\n".join(L)
    else:
        path = _bound(base, binds, LAB + "/config_db.json")
        if not path:
            return False
        with open(path) as fh:
            db = json.load(fh)
        ports = db.setdefault("PORT", {})
        mtu = next((p["mtu"] for p in ports.values() if p.get("admin_status") == "up" and p.get("mtu")), "1500")
        ports[ifname] = dict(ports.get(ifname) or {}, admin_status="up", mtu=mtu, description="to %s" % peer)
        if addr:
            itf = db.setdefault("INTERFACE", {})
            itf.setdefault(ifname, {})
            itf["%s|%s" % (ifname, addr)] = {}
        text = json.dumps(db, indent=2) + "\n"
    with open(path, "r+") as fh:
        fh.write(text)
        fh.truncate()
    return True


# what docker-sonic-vs fills in by itself at every start
SONIC_DEFAULT_TABLES = ("BREAKOUT_CFG", "BUFFER_", "CABLE_LENGTH", "DSCP_TO_TC_MAP", "FEATURE", "LOGGER",
                        "MAP_PFC_", "PORT_QOS_MAP", "SCHEDULER", "TC_TO_", "WRED_PROFILE")


def clean_sonic_db(raw, wanted):
    """`sonic-cfggen -d --print-data` -> what belongs in the node's config_db.json.
    wanted: ports the lab uses; the others stay as the image has them."""
    db = json.loads(raw[raw.index("{"):])
    db = {t: v for t, v in db.items() if not t.startswith(SONIC_DEFAULT_TABLES)}
    meta = (db.get("DEVICE_METADATA") or {}).get("localhost") or {}
    for k in ("mac", "platform", "hwsku", "switch_type"):
        meta.pop(k, None)
    keep = ("admin_status", "mtu", "description")
    db["PORT"] = {p: {k: x for k, x in v.items() if k in keep} for p, v in (db.get("PORT") or {}).items()
                  if p in wanted or v.get("admin_status") == "up"}
    return json.dumps(db, indent=2, sort_keys=True) + "\n"
