"""Local Gazebo process identity, independent of navigation/formation algorithms."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import ipaddress
import os
from pathlib import Path
import socket
from urllib.parse import urlsplit
import xmlrpc.client


class _TimeoutTransport(xmlrpc.client.Transport):
    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = 1.0
        return connection


def _local_node_uri(uri: str) -> bool:
    parsed = urlsplit(uri)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username:
        return False
    host = parsed.hostname.lower().rstrip(".")
    local_names = {"localhost", socket.gethostname().lower().rstrip("."),
                   socket.getfqdn().lower().rstrip(".")}
    if host in local_names:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    return host in {
        item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None)
    }


def _process_instance(pid: int, *, proc_root: Path = Path("/proc")) -> tuple[str, datetime]:
    if type(pid) is not int or pid <= 0:
        raise ValueError("simulation_process_id_invalid")
    process = proc_root / str(pid)
    if process.joinpath("comm").read_text().strip() != "gzserver":
        raise ValueError("simulation_process_not_gazebo")
    # /proc/PID/stat field 22 is in clock ticks since boot. btime is rounded
    # down to seconds, so this is a conservative lower bound on wall start.
    stat = process.joinpath("stat").read_text()
    ticks = int(stat.rsplit(")", 1)[1].split()[19])
    boot_time = next(
        int(line.split()[1])
        for line in proc_root.joinpath("stat").read_text().splitlines()
        if line.startswith("btime ")
    )
    boot_id = proc_root.joinpath("sys/kernel/random/boot_id").read_text().strip()
    if not boot_id or ticks <= 0:
        raise ValueError("simulation_process_identity_invalid")
    started = datetime.fromtimestamp(
        boot_time + ticks / os.sysconf("SC_CLK_TCK"), tz=timezone.utc
    )
    identity = sha256(f"{boot_id}:{pid}:{ticks}".encode()).hexdigest()
    return identity, started


def observe_gazebo_instance(*, robot_id: str) -> dict:
    """Prove a local simulator generation using bounded ROS XMLRPC probes.

    The caller must additionally gather fresh robot stop evidence. A clock
    reset, roslaunch UUID, or a Gateway restart never changes this identity.
    Remote/container-inaccessible processes need a separate trusted adapter.
    """

    caller = "/fireclaw_simulation_restart_probe"
    master_uri = os.environ.get("ROS_MASTER_URI", "http://localhost:11311")
    with xmlrpc.client.ServerProxy(master_uri, transport=_TimeoutTransport()) as master:
        code, _, simulation = master.getParam(caller, "/use_sim_time")
        if code != 1 or simulation is not True:
            raise ValueError("simulation_clock_required")
        code, _, state = master.getSystemState(caller)
        if code != 1 or set(dict(state[0]).get("/clock", ())) != {"/gazebo"}:
            raise ValueError("simulation_clock_owner_unverified")
        code, _, node_uri = master.lookupNode(caller, "/gazebo")
        if code != 1 or not _local_node_uri(node_uri):
            raise ValueError("local_simulation_process_required")
        with xmlrpc.client.ServerProxy(node_uri, transport=_TimeoutTransport()) as node:
            code, _, pid = node.getPid(caller)
            if code != 1:
                raise ValueError("simulation_process_unavailable")
            identity, started = _process_instance(pid)
            code, _, checked_pid = node.getPid(caller)
            if code != 1 or checked_pid != pid:
                raise ValueError("simulation_process_changed")
            if _process_instance(pid)[0] != identity:
                raise ValueError("simulation_process_changed")
        code, _, checked_uri = master.lookupNode(caller, "/gazebo")
        if code != 1 or checked_uri != node_uri:
            raise ValueError("simulation_process_changed")
    now = datetime.now(timezone.utc)
    return {
        "schema_version": 1,
        "deployment_mode": "simulation",
        "robot_id": robot_id,
        "runtime_kind": "gazebo",
        "runtime_id": identity,
        "started_at": started.isoformat(),
        "observed_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=10)).isoformat(),
    }
