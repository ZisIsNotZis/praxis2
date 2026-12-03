"""Carry a dedicated systemd service's delegated PID limits across restart."""

import argparse
import json
import os
from contextlib import suppress
from pathlib import Path

from .process_exit import C_GROUP_ROOT, COMMAND_POOL, cgroup_membership
from .builtin_tools import write_atomic


def controllers(group):
    return group / "cgroup.subtree_control"


def pids_enabled(group):
    try:
        return "pids" in controllers(group).read_text().split()
    except FileNotFoundError:
        return False


def managed_groups(service):
    pool = service / COMMAND_POOL
    return [pool, *service.glob("praxis2-process-*"), *pool.glob("praxis2-process-*")]


def snapshot(service, state):
    try:
        saved = json.loads(state.read_bytes())
    except FileNotFoundError:
        return None
    if saved["service"] != service.name or saved["inode"] != service.stat().st_ino:
        return None
    return saved


def park(service, state):
    if not pids_enabled(service):
        return
    pool = service / COMMAND_POOL
    if snapshot(service, state) is None:
        limits = {}
        for group in managed_groups(service):
            with suppress(FileNotFoundError):
                limits[str(group.relative_to(service))] = (group / "pids.max").read_text().strip()
        saved = {"service": service.name, "inode": service.stat().st_ino,
                 "pool_enabled": pids_enabled(pool), "limits": limits}
        write_atomic(state, json.dumps(saved).encode())
    # With an enabled controller and live children, systemd on recent versions
    # cannot spawn its next main executor in the service root.
    if pids_enabled(pool):
        controllers(pool).write_text("-pids")
    controllers(service).write_text("-pids")


def restore(service, state):
    saved = snapshot(service, state)
    if saved is not None:
        controllers(service).write_text("+pids")
        pool = service / COMMAND_POOL
        if saved["pool_enabled"] and pool.is_dir():
            controllers(pool).write_text("+pids")
        for group in managed_groups(service):
            limit = saved["limits"].get(str(group.relative_to(service)))
            if limit is not None:
                with suppress(FileNotFoundError):
                    (group / "pids.max").write_text(limit)
    state.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "park"))
    parser.add_argument("state", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    membership = cgroup_membership()
    service = membership.parent
    if service == C_GROUP_ROOT or not service.name.endswith(".service"):
        parser.error("Run this hook in a dedicated systemd service subgroup.")
    if args.action == "park":
        if membership.name != ".control" or args.command:
            parser.error("Use the park hook as ExecStopPost.")
        park(service, args.state)
    else:
        if membership.name == ".control" or not args.command:
            parser.error("Use the start hook as ExecStart with DelegateSubgroup and a command.")
        restore(service, args.state)
        os.execvp(args.command[0], args.command)


if __name__ == "__main__":
    main()
