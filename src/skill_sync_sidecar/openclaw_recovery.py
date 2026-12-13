"""Bounded, opt-in recovery of OpenClaw's direct NAS WebDAV path."""
from __future__ import annotations

import errno
import os
import socket
import subprocess
import time
from copy import copy
from urllib.parse import urlsplit

from .remote import WebDavRemote

NAS = ("100.123.208.32", 5005)
COOLDOWN = 15 * 60


def _probe():
    try:
        with socket.create_connection(NAS, timeout=5):
            return "reachable"
    except (socket.timeout, TimeoutError):
        return "timeout"
    except OSError as exc:
        return "timeout" if exc.errno == errno.ETIMEDOUT else "unavailable"


def _refresh(action):
    try:
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", "/usr/bin/tailscale", "debug", action],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=8, check=False,
        )
        return "ok" if result.returncode == 0 else "failed"
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "unavailable"


class NetworkRecovery:
    """One cooldown for the daemon lifetime, including unsuccessful refreshes."""

    def __init__(self):
        self.next_allowed = 0.0
        self.event = None

    def __call__(self):
        if self.event is not None:
            return
        now = time.monotonic()
        if now < self.next_allowed:
            self.event = {"action": "cooldown", "remaining_seconds": int(self.next_allowed - now)}
            return
        probe = _probe()
        if probe != "timeout":
            self.event = {"action": "skip", "tcp": probe}
            return

        self.next_allowed = now + COOLDOWN
        self.event = {"action": "refresh", "tcp": probe}
        self.event["restun"] = _refresh("restun")
        time.sleep(3)
        self.event["netmap"] = _refresh("force-netmap-update")
        time.sleep(2)
        self.event["tcp_after"] = _probe()


def configure_recovery(remote, target, writer_policy, dry_run):
    if (dry_run or writer_policy != "pull-only" or target != "mixed-scope-root"
            or os.environ.get("SKILL_SYNC_OPENCLAW_PULL") != "1"
            or os.environ.get("SKILL_SYNC_OPENCLAW_RECOVERY") != "1"
            or not isinstance(remote, WebDavRemote)):
        return remote, None
    url = urlsplit(remote.base_url)
    if url.scheme != "http" or url.netloc != "%s:%d" % NAS:
        return remote, None
    # Don't leave a privileged recovery hook on a client shared with other jobs.
    client = copy(remote)
    recovery = NetworkRecovery()
    client.on_read_timeout = recovery
    return client, recovery
