"""Batch SSH lifecycle tests using loopback proxy sockets and a fake ssh."""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

FAKE_SSH = """
import json
import os
import signal
import sys
from pathlib import Path

args = sys.argv[1:]
target = args[-1]
control_socket = Path(args[args.index("-S") + 1])
events = Path(os.environ["TEST_SSH_EVENTS"])

def record(event, **fields):
    line = json.dumps(dict(event=event, target=target, **fields)) + "\\n"
    fd = os.open(events, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)

if "-O" in args:
    assert args[args.index("-O") + 1] == "forward"
    assert control_socket.exists()
    bind, remote, destination, local = args[args.index("-R") + 1].split(":")
    assert bind == destination == "127.0.0.1"
    record("forward", remote=int(remote), local=int(local))
    if target == "busy-host":
        sys.exit("remote port forwarding failed")
else:
    assert "-N" in args and "-T" in args
    assert "BatchMode=yes" in args
    record("master", pid=os.getpid())
    if target == "missing-host":
        print("Permission denied (publickey)", file=sys.stderr)
        sys.exit(255)
    control_socket.touch()
    while True:
        signal.pause()
"""


class BatchTunnelTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log_file = self.root / "connections.jsonl"
        self.events_file = self.root / "ssh-events.jsonl"
        self.output_file = self.root / "tunnel-output.txt"
        ssh = self.root / "ssh"
        ssh.write_text(f"#!{sys.executable}\n" + FAKE_SSH, encoding="utf-8")
        ssh.chmod(0o700)

    def start_tunnel(self, hosts, port=None):
        hosts_file = self.root / "servers.txt"
        hosts_file.write_bytes(hosts.encode("utf-8"))
        env = dict(
            os.environ,
            PATH=str(self.root) + os.pathsep + os.environ["PATH"],
            TUNNEL_PYTHON_BIN=sys.executable,
            TUNNEL_LOG_FILE=str(self.log_file),
            TUNNEL_REMOTE_HOST="single-host-ignored-in-batch",
            TEST_SSH_EVENTS=str(self.events_file),
        )
        env.pop("TUNNEL_PROXY_PORT", None)
        if port is not None:
            env["TUNNEL_PROXY_PORT"] = str(port)
        with self.output_file.open("wb") as output:
            self.process = subprocess.Popen(
                ["bash", str(REPO / "proxy-tunnel.sh"), "--hosts-file", str(hosts_file)],
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        self.addCleanup(self.stop_processes)

    def stop_processes(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        # Also clean up the test's private process group if the launcher leaked children.
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait(timeout=5)

    def wait_until(self, condition):
        deadline = time.monotonic() + 8
        while not condition():
            if time.monotonic() >= deadline or self.process.poll() is not None:
                self.fail(self.output_file.read_text(encoding="utf-8"))
            time.sleep(0.02)

    def read_events(self, event):
        if not self.events_file.exists():
            return []
        rows = [json.loads(line) for line in self.events_file.read_text(encoding="utf-8").splitlines()]
        return [row for row in rows if row["event"] == event]

    def output_contains(self, text):
        return text in self.output_file.read_text(encoding="utf-8")

    def assert_recorded_request(self, port):
        with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
            client.sendall(b"CONNECT mirror.example:80 HTTP/1.1\r\n\r\n")
            with client.makefile("rb") as response:
                self.assertEqual(response.readline(), b"HTTP/1.1 403 Forbidden\r\n")

    def assert_closed(self, port):
        with socket.socket() as client:
            client.settimeout(0.2)
            self.assertRaises(ConnectionRefusedError, client.connect, ("127.0.0.1", port))

    def test_batch_forwards_distinct_local_ports_and_logs_each_source(self):
        self.start_tunnel(
            "# inventory\r\n\r\nalice@192.0.2.11\r\n2001:db8::12\r\n"
            "alice@192.0.2.11\r\ncompute-alias"
        )
        self.wait_until(lambda: len(self.read_events("forward")) >= 3)
        targets = {"alice@192.0.2.11", "2001:db8::12", "compute-alias"}
        self.wait_until(lambda: all(self.output_contains(f"[{target}] Ready") for target in targets))
        forwards = self.read_events("forward")
        self.assertCountEqual([row["target"] for row in forwards], targets)
        self.assertEqual({entry["remote"] for entry in forwards}, {65080})
        ports = {entry["local"] for entry in forwards}
        self.assertEqual(len(ports), 3)
        for port in ports:
            self.assert_recorded_request(port)
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertCountEqual(
            [(row["source_server"], row["host"], row["status"]) for row in rows],
            [(source, "mirror.example", 403) for source in ("192.0.2.11", "2001:db8::12", "compute-alias")],
        )
        self.process.send_signal(signal.SIGINT)
        self.assertEqual(self.process.wait(timeout=8), 130)
        for port in ports:
            self.assert_closed(port)
        masters = self.read_events("master")
        self.assertCountEqual([row["target"] for row in masters], targets)
        for master in masters:
            self.assertRaises(ProcessLookupError, os.kill, master["pid"], 0)

    def test_forward_failure_and_later_disconnect_keep_other_tunnel_running(self):
        self.start_tunnel("busy-host\nfirst-host\nsecond-host\n", port=16580)
        self.wait_until(lambda: len(self.read_events("forward")) == 3)
        self.wait_until(lambda: self.output_contains("remote port forwarding failed"))
        self.wait_until(lambda: self.output_contains("[first-host] Ready"))
        forwards = {row["target"]: row for row in self.read_events("forward")}
        self.assertEqual({entry["remote"] for entry in forwards.values()}, {16580})
        first_pid = next(row["pid"] for row in self.read_events("master") if row["target"] == "first-host")
        os.kill(first_pid, signal.SIGTERM)

        def stopped_ports_closed():
            for host in ("busy-host", "first-host"):
                try:
                    with socket.create_connection(("127.0.0.1", forwards[host]["local"]), timeout=0.2):
                        return False
                except ConnectionRefusedError:
                    continue
            return True

        self.wait_until(stopped_ports_closed)
        self.assertIsNone(self.process.poll())
        output = self.output_file.read_text(encoding="utf-8")
        self.assertIn("busy-host", output)
        self.assertIn("first-host", output)
        self.assert_recorded_request(forwards["second-host"]["local"])

    def test_all_failed_exits_unsuccessfully(self):
        self.start_tunnel("busy-host\nmissing-host\n")
        self.assertNotEqual(self.process.wait(timeout=8), 0)
        output = self.output_file.read_text(encoding="utf-8")
        self.assertIn("busy-host", output)
        self.assertIn("missing-host", output)
        for entry in self.read_events("forward"):
            self.assert_closed(entry["local"])

    def test_invalid_line_prevents_starting_any_ssh_process(self):
        self.start_tunnel("compute-alias\n\ninvalid target\n")
        self.assertNotEqual(self.process.wait(timeout=8), 0)
        self.assertRegex(self.output_file.read_text(encoding="utf-8"), r"(?:servers\.txt:3|line 3)")
        self.assertFalse(self.events_file.exists())


if __name__ == "__main__":
    unittest.main()
