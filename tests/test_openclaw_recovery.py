import json
import os
import socket
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from skill_sync_sidecar.daemon import run_sync_daemon
from skill_sync_sidecar.openclaw_recovery import NAS, configure_recovery
from skill_sync_sidecar.remote import RemoteError, WebDavRemote


def index():
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"snapshot_id":"v1","skills":[]}'
    return response


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        def start(patcher):
            self.addCleanup(patcher.stop)
            return patcher.start()

        start(patch.dict(os.environ, {"SKILL_SYNC_OPENCLAW_PULL": "1",
                                      "SKILL_SYNC_OPENCLAW_RECOVERY": "1"}))
        self.request = start(patch("skill_sync_sidecar.remote.urlopen"))
        self.connect = start(patch("socket.create_connection"))
        self.run = start(patch("subprocess.run"))
        self.run.return_value.returncode = 0
        start(patch("time.sleep"))
        self.remote = WebDavRemote("http://%s:%d/public-sync" % NAS, "user", "secret", retry_delay=0)
        self.args = ("mixed-scope-root", "pull-only", False)

    def cycles(self, count):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "local").mkdir()
            state = root / "state"
            run_sync_daemon(root / "local", self.remote, "current", root / "cache", root / "work",
                            writer_policy="pull-only", target="mixed-scope-root", allow_new=True,
                            dry_run=False, stop_on_blocked=False, max_cycles=count,
                            sleep_fn=lambda _: None, state_file=state)
            self.assertNotIn("secret", state.read_text())
            return json.loads(state.read_text())["cycles"]

    def test_recover_before_last_get_and_cool_down_across_cycles(self):
        self.request.side_effect = [URLError(socket.timeout()), TimeoutError(), index(),
                                    TimeoutError(), TimeoutError(), index(), index()]
        self.connect.side_effect = [socket.timeout(), MagicMock()]
        first, second, third = self.cycles(3)
        self.assertEqual(first["network_recovery"], dict(action="refresh", tcp="timeout",
                         restun="ok", netmap="ok", tcp_after="reachable"))
        self.assertEqual(second["network_recovery"]["action"], "cooldown")
        self.assertNotIn("network_recovery", third)
        self.assertEqual(self.request.call_count, 7)
        for cycle in (first, second, third):
            self.assertEqual(cycle["status"], "complete")
            self.assertEqual(cycle["uploaded"], 0)
        self.assertIsNone(self.remote.on_read_timeout)
        self.assertEqual(self.run.call_count, 2)
        for call, action in zip(self.run.call_args_list, ("restun", "force-netmap-update")):
            self.assertEqual(call.args[0], ["/usr/bin/sudo", "-n", "/usr/bin/tailscale", "debug", action])
            self.assertEqual(call.kwargs["timeout"], 8)
        self.connect.assert_called_with(NAS, timeout=5)

    def test_failed_commands_preserve_failure_and_limit_attempts(self):
        self.connect.side_effect = socket.timeout()
        self.run.side_effect = [FileNotFoundError(), subprocess.TimeoutExpired("debug", 8)]
        self.request.side_effect = TimeoutError()
        failed, again = self.cycles(2)
        self.assertEqual(failed["error_type"], "RemoteError")
        self.assertEqual(failed["network_recovery"], dict(action="refresh", tcp="timeout",
                         restun="unavailable", netmap="timeout", tcp_after="timeout"))
        self.assertEqual(again["network_recovery"]["action"], "cooldown")
        self.assertEqual(self.run.call_count, 2)
        self.assertEqual(self.request.call_count, 6)

    def test_cooldown_expires_even_on_permission_failure(self):
        _, recovery = configure_recovery(self.remote, *self.args)
        self.connect.side_effect = socket.timeout()
        self.run.return_value.returncode = 1
        with patch("time.monotonic", side_effect=[10, 909, 910]):
            for expected in ("refresh", "cooldown", "refresh"):
                recovery.event = None
                recovery()
                self.assertEqual(recovery.event["action"], expected)
        self.assertEqual(recovery.event["restun"], "failed")
        self.assertEqual(self.run.call_count, 4)

    def test_skip_if_tcp_is_responsive_or_refused(self):
        self.connect.side_effect = [MagicMock(), ConnectionRefusedError()]
        for tcp in ("reachable", "unavailable"):
            self.request.side_effect = [TimeoutError(), TimeoutError(), index()]
            cycle, = self.cycles(1)
            self.assertEqual(cycle["network_recovery"], dict(action="skip", tcp=tcp))
            self.assertEqual(cycle["status"], "complete")
        self.run.assert_not_called()

    def test_no_trigger_on_http_errors_writes_or_mixed_errors(self):
        client, recovery = configure_recovery(self.remote, *self.args)
        for code in (401, 403, 500):
            self.request.side_effect = HTTPError("http://example.org", code, "error", {}, MagicMock())
            self.addCleanup(self.request.side_effect.close)
            with self.assertRaises(RemoteError):
                client.get_bytes("index.json")
        self.request.side_effect = TimeoutError()
        with self.assertRaises(RemoteError):
            client.put_bytes("data", b"content")
        client.retries = 3
        self.request.side_effect = [TimeoutError(), URLError(ConnectionResetError()), TimeoutError(), index()]
        client.get_bytes("index.json")
        self.assertIsNone(recovery.event)
        self.connect.assert_not_called()
        self.run.assert_not_called()

    def test_requires_live_openclaw_pull_and_exact_endpoint(self):
        for args in (("global", "pull-only", False), ("mixed-scope-root", "push-pull", False),
                     ("mixed-scope-root", "pull-only", True)):
            self.assertIsNone(configure_recovery(self.remote, *args)[1])
        for url in ("http://example.org:5005", "http://user@%s:%d" % NAS, "http://%s:80" % NAS[0]):
            self.assertIsNone(configure_recovery(WebDavRemote(url), *self.args)[1])
        for key in ("SKILL_SYNC_OPENCLAW_PULL", "SKILL_SYNC_OPENCLAW_RECOVERY"):
            with patch.dict(os.environ, {key: "0"}):
                self.assertIsNone(configure_recovery(self.remote, *self.args)[1])
