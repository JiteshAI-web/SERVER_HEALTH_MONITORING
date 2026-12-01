"""Passive Linux network data and narrowly configured reachability checks."""
import errno
import ipaddress
import json
from pathlib import Path
import re
import socket
import subprocess
from time import monotonic

import psutil

from agents.analysis import counter_delta
from collectors.thermal import read

COUNTERS = ("rx_bytes", "tx_bytes", "rx_errors", "tx_errors", "rx_dropped", "tx_dropped")
METRICS = {
    "telemetry", "link_up", "mtu", "link_speed_mbps", "has_ip_address", "link_utilization_pct",
    "default_route_present", "dhcp_lease", "network_reachable", "internet_reachable", "latency_ms", "firewall_input_hook",
    *COUNTERS, *(name + "_per_sec" for name in COUNTERS),
}


def command(argv, timeout=2):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def read_default_routes(proc=Path("/proc")):
    ipv4 = read(proc / "net/route")
    ipv6 = read(proc / "net/ipv6_route")
    routes = []
    for line in (ipv4 or "").splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 8 and fields[1] == fields[7] == "00000000":
            try:
                if int(fields[3], 16) & 1:
                    gateway = ipaddress.IPv4Address(bytes.fromhex(fields[2])[::-1])
                    routes.append({"interface": fields[0], "gateway": str(gateway), "family": 4})
            except ValueError:
                continue
    for line in (ipv6 or "").splitlines():
        fields = line.split()
        if len(fields) == 10 and fields[0] == "0" * 32 and fields[1] == "00":
            try:
                if int(fields[8], 16) & 1 and fields[-1] != "lo":
                    gateway = ipaddress.IPv6Address(bytes.fromhex(fields[4]))
                    routes.append({"interface": fields[-1], "gateway": str(gateway), "family": 6})
            except ValueError:
                continue
    return routes if routes or (ipv4 is not None and ipv6 is not None) else None


def read_resolver():
    data = read(Path("/etc/resolv.conf"))
    return [fields[1] for line in (data or "").splitlines()
            if (fields := line.split()) and fields[0] == "nameserver" and len(fields) > 1]


def firewall_input_hook():
    reply = command(["nft", "-j", "list", "ruleset"])
    if reply is None or reply.returncode:
        return None
    try:
        chains = [item["chain"] for item in json.loads(reply.stdout)["nftables"] if "chain" in item]
        return int(any(chain.get("hook") == "input" and chain.get("type") == "filter"
                       and chain.get("family") in {"ip", "ip6", "inet"} for chain in chains))
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def dhcp_lease(interface, sys=Path("/sys"), runtime=Path("/run")):
    index = read(sys / "class/net" / interface / "ifindex")
    if index and index.isdigit():
        lease = read(runtime / "systemd/netif/leases" / index)
        if lease:
            fields = dict(line.split("=", 1) for line in lease.splitlines() if "=" in line)
            try:
                address = str(ipaddress.IPv4Address(fields["ADDRESS"]))
            except (ValueError, KeyError):
                pass
            else:
                return 1, {"backend": "systemd-networkd", "address": address,
                           "server_identifier": fields.get("SERVER_ADDRESS")}
    reply = command(["nmcli", "-t", "-g", "DHCP4.OPTION", "device", "show", interface])
    if reply is None or reply.returncode:
        return None, {}
    options = {}
    for line in reply.stdout.splitlines():
        key, separator, value = line.partition(" = ")
        if separator:
            options[key.removeprefix("DHCP4.OPTION:")] = value
    address = options.get("ip_address")
    if address:
        return 1, {"backend": "NetworkManager", "address": address,
                   "server_identifier": options.get("dhcp_server_identifier")}
    return None, {}


def integer(path):
    try:
        return int(read(path))
    except (TypeError, ValueError):
        return None


class InterfaceCollector:
    def __init__(self):
        self.previous = {}

    def read(self, name, now, max_elapsed, dhcp_expected=False):
        path = Path("/sys/class/net") / name
        operstate = read(path / "operstate")
        carrier = integer(path / "carrier")
        flags = read(path / "flags")
        admin_down = flags is not None and re.fullmatch(r"0x[0-9a-fA-F]+", flags) and not int(flags, 16) & 1
        link = 0 if admin_down or operstate == "down" else carrier if carrier in (0, 1) else None
        if link is None and operstate == "up":
            link = 1
        try:
            addresses = [{"address": entry.address.split("%")[0], "netmask": entry.netmask}
                         for entry in psutil.net_if_addrs().get(name, [])
                         if entry.family in (socket.AF_INET, socket.AF_INET6)]
        except (OSError, RuntimeError):
            addresses = None
        valid_addresses = (None if addresses is None else
                           int(any(not ipaddress.ip_address(item["address"]).is_link_local
                                   for item in addresses)))
        values = {counter: integer(path / "statistics" / counter) for counter in COUNTERS}
        index = integer(path / "ifindex")
        before = self.previous.get(name)
        self.previous[name] = (now, index, values.copy())
        for key in COUNTERS:
            value = values[key]
            rate = None
            if before and index is not None and before[1] == index and 0 < now - before[0] <= max_elapsed:
                old = before[2][key]
                if old is not None and value is not None:
                    delta = counter_delta({key: old}, {key: value})
                    rate = delta / (now - before[0]) if delta is not None else None
            values[key + "_per_sec"] = rate
        speed = integer(path / "speed")
        directions = [values[key + "_per_sec"] for key in ("rx_bytes", "tx_bytes")]
        values.update(link_up=link, mtu=integer(path / "mtu"), has_ip_address=valid_addresses,
                      link_speed_mbps=speed if speed and speed > 0 else None,
                      link_utilization_pct=(max(directions) * 800 / (speed * 1_000_000)
                                            if speed and speed > 0 and None not in directions else None))
        lease, dhcp_details = dhcp_lease(name) if dhcp_expected else (None, {})
        if lease == 1 and addresses is not None:
            lease = int(any(lease_address["address"] == dhcp_details["address"] for lease_address in addresses))
        values["dhcp_lease"] = lease
        values["telemetry"] = 1 if link is not None else None
        details = {"addresses": addresses, "operstate": operstate, "interface_index": index,
                   "duplex": read(path / "duplex"), "dhcp": dhcp_details}
        return values, details


def probe(target, timeout):
    start = monotonic()
    if target.method == "icmp":
        flag = "-6" if target.address.version == 6 else "-4"
        response = command(["ping", flag, "-n", "-c", "1", "-W", str(max(0.1, timeout - 0.2)), str(target.address)], timeout)
        if response is None or response.returncode not in (0, 1):
            return None, None, "ICMP probe unavailable or exceeded its execution limit"
        if response.returncode == 1:
            return 0, None, "No ICMP reply"
        match = re.search(r"time[=<]([\d.]+)", response.stdout)
        return 1, float(match[1]) if match else None, "ICMP reply"
    family = socket.AF_INET6 if target.address.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as handle:
            handle.settimeout(timeout)
            handle.connect((str(target.address), target.port))
        return 1, (monotonic() - start) * 1000, "TCP connection established"
    except (TimeoutError, ConnectionRefusedError):
        return 0, None, "TCP connection timed out or was refused"
    except OSError as error:
        if error.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ECONNRESET}:
            return 0, None, "TCP endpoint unreachable"
        return None, None, "Observer could not run TCP probe"
