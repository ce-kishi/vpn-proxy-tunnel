"""Loopback CONNECT proxy tests; no external network access."""

import io
import json
import os
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import http_connect_proxy as proxy


@contextmanager
def client_socket(address):
    with socket.socket() as client:
        client.settimeout(3)
        client.connect(address)
        yield client


def rejected_status(address, request):
    with client_socket(address) as client, client.makefile("rb") as reader:
        client.sendall(request)
        response = reader.readline()
    return int(response.split(b" ", 2)[1])


def read_log(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        directory = resources.enter_context(tempfile.TemporaryDirectory())
        self.log_path = Path(directory) / "connections.jsonl"
        self.log = resources.enter_context(proxy.ConnectionLog(self.log_path))
        self.server = proxy.ThreadedProxy(("127.0.0.1", 0), self.log)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def test_disallowed_connect_and_get_never_contact_upstream(self):
        cases = [
            (f"CONNECT example.com:{port} HTTP/1.1\r\n\r\n".encode(), b"403 Forbidden")
            for port in (22, 80, 444, 8443, 65535)
        ] + [
            (b"GET http://example.com/ HTTP/1.1\r\n\r\n", b"405 Method Not Allowed"),
        ]
        with patch.object(proxy.socket, "create_connection") as connect:
            for request, expected in cases:
                with self.subTest(request=request), client_socket(self.server.server_address) as client:
                    client.sendall(request)
                    self.assertIn(expected, client.recv(4096))
            connect.assert_not_called()

    def test_arbitrary_hosts_on_port_443_are_contacted(self):
        for host in ("example.com", "updates.vendor.example", "127.0.0.1", "10.0.0.1"):
            with (
                self.subTest(host=host),
                patch.object(proxy.socket, "create_connection", side_effect=OSError) as connect,
                client_socket(self.server.server_address) as client,
            ):
                client.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
                self.assertIn(b"502 Bad Gateway", client.recv(4096))
                connect.assert_called_once_with((host, 443), timeout=15)

    def test_logs_rejections_and_separate_upstream_failure_reasons(self):
        address = self.server.server_address
        for error in (socket.gaierror("dns failed"), ConnectionRefusedError("connect failed")):
            with patch.object(proxy.socket, "create_connection", side_effect=error):
                self.assertEqual(rejected_status(address, b"CONNECT mirror.example:443 HTTP/1.1\r\n\r\n"), 502)
        self.assertEqual(rejected_status(address, b"CONNECT mirror.example:80 HTTP/1.1\r\n\r\n"), 403)
        self.assertEqual(rejected_status(address, b"GET /private-token HTTP/1.1\r\n\r\n"), 405)
        self.assertEqual(rejected_status(address, b"CONNECT \xff:443 HTTP/1.1\r\n\r\n"), 400)
        self.assertEqual(rejected_status(address, b"CONNECT mirror.example:bad HTTP/1.1\r\n\r\n"), 502)
        rows = read_log(self.log_path)
        self.assertEqual([(row["status"], row["result"], row["reason"]) for row in rows], [
            (502, "failure", "dns_error"),
            (502, "failure", "connect_error"),
            (403, "denied", "port_not_allowed"),
            (405, "denied", "method_not_allowed"),
            (400, "denied", "invalid_request"),
            (502, "failure", "invalid_port"),
        ])
        self.assertEqual([(row["host"], row["port"]) for row in rows[:3]], [
            ("mirror.example", 443), ("mirror.example", 443), ("mirror.example", 80),
        ])
        self.assertTrue(all(row["ip"] is None for row in rows))
        self.assertNotIn("private-token", self.log_path.read_text(encoding="utf-8"))

    def test_header_limit_excludes_early_data_and_logs_only_connection_metadata(self):
        prefix = b"CONNECT mirror.example:443 HTTP/1.1\r\nProxy-Authorization: secret-header\r\nX-Pad: "
        end = b"\r\n\r\n"
        header = prefix + b"a" * (proxy.MAX_HEADER - len(prefix) - len(end)) + end
        payload = b"early bytes including secret-payload"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            upstream = socket.create_connection(listener.getsockname())
            self.addCleanup(upstream.close)
            peer, _ = listener.accept()
        peer.settimeout(3)
        with (
            peer, patch.object(proxy.socket, "create_connection", return_value=upstream),
            client_socket(self.server.server_address) as client, peer.makefile("rb") as reader,
        ):
            client.sendall(header + payload)
            client.shutdown(socket.SHUT_WR)
            self.assertIn(b"200 Connection Established", client.recv(4096))
            self.assertEqual(reader.read(), payload)
            peer.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(1), b"")
        row, = read_log(self.log_path)
        self.assertIsNotNone(datetime.fromisoformat(row.pop("timestamp")).utcoffset())
        self.assertEqual(row, {
            "host": "mirror.example", "port": 443, "ip": "127.0.0.1", "status": 200,
            "result": "success", "reason": "connected",
        })

        oversized = prefix + b"a" * (proxy.MAX_HEADER - len(prefix) - len(end) + 1) + end
        self.assertEqual(rejected_status(self.server.server_address, oversized), 431)
        self.assertEqual(read_log(self.log_path)[1]["reason"], "header_too_large")

    def test_concurrent_requests_leave_complete_distinct_rows(self):
        hosts = [f"mirror-{number}.example" for number in range(12)]

        def request(host):
            request_line = f"CONNECT {host}:80 HTTP/1.1\r\n\r\n".encode()
            return rejected_status(self.server.server_address, request_line)

        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(list(workers.map(request, hosts)), [403] * len(hosts))
        self.assertCountEqual([row["host"] for row in read_log(self.log_path)], hosts)

    def test_log_write_failure_warns_and_still_relays(self):
        upstream, peer = socket.socketpair()
        self.addCleanup(upstream.close)
        peer.settimeout(3)
        with (
            peer, patch.object(proxy.socket, "create_connection", return_value=upstream),
            patch.object(proxy.os, "write", side_effect=OSError("disk full")),
            redirect_stderr(io.StringIO()) as warning,
            client_socket(self.server.server_address) as client,
        ):
            client.sendall(b"CONNECT mirror.example:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"200 Connection Established", client.recv(4096))
            client.sendall(b"still works")
            self.assertEqual(peer.recv(32), b"still works")
            peer.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(1), b"")
        self.assertIn("disk full", warning.getvalue())

    def test_allowed_connect_relays_bytes_in_both_directions(self):
        upstream, peer = socket.socketpair()
        self.addCleanup(upstream.close)
        peer.settimeout(3)
        # The handler owns upstream; closing it here while select() is running
        # would race the server thread and emit an asynchronous bad-FD error.
        with peer, patch.object(
            proxy.socket, "create_connection", return_value=upstream
        ) as connect:
            with client_socket(self.server.server_address) as client:
                client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\n\r\nrequest bytes")
                self.assertIn(b"200 Connection Established", client.recv(4096))
                self.assertEqual(peer.recv(4096), b"request bytes")
                peer.sendall(b"response bytes")
                self.assertEqual(client.recv(4096), b"response bytes")
                peer.shutdown(socket.SHUT_WR)
            connect.assert_called_once_with(("example.com", 443), timeout=15)
            deadline = time.monotonic() + 3
            while upstream.fileno() != -1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(upstream.fileno(), -1, "handler did not close its socket")

    def test_upstream_response_is_relayed_while_upload_is_backpressured(self):
        upstream, peer = socket.socketpair()
        upstream.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        self.addCleanup(upstream.close)
        peer.settimeout(3)
        with (
            peer,
            patch.object(proxy.socket, "create_connection", return_value=upstream),
            client_socket(self.server.server_address) as client,
        ):
            client.sendall(b"CONNECT archive.ubuntu.com:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"200 Connection Established", client.recv(4096))
            # Fill the proxy's upstream send buffer without blocking this test.
            client.sendall(b"x" * 65536)
            self.assertEqual(peer.recv(1), b"x")
            peer.sendall(b"early rejection")
            self.assertEqual(client.recv(4096), b"early rejection")

    def test_idle_select_wakeup_does_not_close_tunnel(self):
        upstream, peer = socket.socketpair()
        self.addCleanup(upstream.close)
        idle = threading.Event()
        real_select = select.select

        def wake_once(*args, **kwargs):
            if not idle.is_set():
                idle.set()
                return [], [], []
            return real_select(*args, **kwargs)

        with (
            peer,
            patch.object(proxy.socket, "create_connection", return_value=upstream),
            patch.object(proxy.select, "select", side_effect=wake_once),
            client_socket(self.server.server_address) as client,
        ):
            client.sendall(b"CONNECT api.openai.com:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"200 Connection Established", client.recv(4096))
            self.assertTrue(idle.wait(3))
            peer.sendall(b"delayed response")
            self.assertEqual(client.recv(4096), b"delayed response")

    def test_half_closed_upload_is_fully_flushed_before_response(self):
        upstream, peer = socket.socketpair()
        upstream.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        self.addCleanup(upstream.close)
        peer.settimeout(3)
        payload = b"upload data" * 30000
        failures = []

        def upload(client):
            try:
                client.sendall(payload)
                client.shutdown(socket.SHUT_WR)
            except OSError as exc:
                failures.append(exc)

        with (
            peer,
            patch.object(proxy.socket, "create_connection", return_value=upstream),
            client_socket(self.server.server_address) as client,
        ):
            client.sendall(b"CONNECT archive.ubuntu.com:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"200 Connection Established", client.recv(4096))
            sender = threading.Thread(target=upload, args=(client,), daemon=True)
            sender.start()
            received = bytearray()
            while True:
                chunk = peer.recv(65536)
                if not chunk:
                    break
                received.extend(chunk)
            sender.join(timeout=3)
            self.assertFalse(sender.is_alive())
            self.assertFalse(failures)
            self.assertEqual(received, payload)
            peer.sendall(b"upload accepted")
            peer.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(4096), b"upload accepted")
            self.assertEqual(client.recv(1), b"")


class CommandLineTests(unittest.TestCase):
    @contextmanager
    def running_proxy(self, directory, *options):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, str(REPO / "http_connect_proxy.py"), str(port), *options],
            env=dict(os.environ, TUNNEL_LOG_FILE=str(Path(directory) / "connections.jsonl")),
            cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while True:
                if process.poll() is not None:
                    self.fail(f"proxy exited early: {process.communicate()}")
                try:
                    with client_socket(("127.0.0.1", port)):
                        break
                except ConnectionRefusedError:
                    if time.monotonic() >= deadline:
                        self.fail("proxy did not start")
                    time.sleep(0.02)
            yield ("127.0.0.1", port)
        finally:
            process.terminate()
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()

    def test_starts_from_an_unrelated_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "connections.jsonl"
            hosts = ("first.example", "second.example")
            for host in hosts:
                with self.running_proxy(directory) as address:
                    request = f"CONNECT {host}:80 HTTP/1.1\r\n\r\n".encode()
                    self.assertEqual(rejected_status(address, request), 403)
            self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual([row["host"] for row in read_log(log_path)], list(hosts))

    def test_default_port_and_log_location(self):
        with (
            patch.dict(os.environ),
            patch.object(sys, "argv", ["http_connect_proxy.py"]),
            patch.object(proxy, "ConnectionLog") as connection_log,
            patch.object(proxy, "ThreadedProxy") as server,
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            os.environ.pop("TUNNEL_LOG_FILE", None)
            proxy.main()
            self.assertEqual(server.call_args.args[0], ("127.0.0.1", 65080))
            log_path = Path.home() / ".local/state/vpn-proxy-tunnel/connections.jsonl"
            connection_log.assert_called_once_with(log_path)
            self.assertIn(str(log_path), stdout.getvalue() + stderr.getvalue())

    def test_occupied_port_exits_unsuccessfully(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            result = subprocess.run(
                [sys.executable, str(REPO / "http_connect_proxy.py"), str(port)],
                env=dict(os.environ, TUNNEL_LOG_FILE=str(Path(directory) / "connections.jsonl")),
                capture_output=True, text=True, timeout=5, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Address already in use", result.stderr)


class TunnelStartupTests(unittest.TestCase):
    def test_single_tunnel_uses_default_port_on_both_ends(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            launcher = root / "python-launcher"
            launcher.write_text(
                '#!/bin/sh\n'
                '[ "$1" = "-c" ] && exit 0\n'
                '[ "$2" = "65080" ] && [ "$3" = "--ready-file" ] || exit 2\n'
                ': > "$4"\n'
                'exec sleep 30\n'
            )
            launcher.chmod(0o700)
            ssh = root / "ssh"
            ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            ssh.chmod(0o700)
            env = dict(
                os.environ,
                PATH=str(root) + os.pathsep + os.environ["PATH"],
                TUNNEL_PYTHON_BIN=str(launcher),
                TUNNEL_REMOTE_HOST="unused-test-host",
            )
            env.pop("TUNNEL_PROXY_PORT", None)
            result = subprocess.run(
                ["/bin/bash", str(REPO / "proxy-tunnel.sh")], env=env,
                capture_output=True, text=True, timeout=5, check=True,
            )
            self.assertIn("127.0.0.1:65080:127.0.0.1:65080", result.stdout.splitlines())

    def run_tunnel(self, directory, port, check_proxy=False, log_path=None):
        root = Path(directory)
        launcher = root / "python-launcher"
        launcher.write_text(
            '#!/bin/sh\nif [ "$1" != "-c" ]; then sleep 0.6; fi\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        launcher.chmod(0o700)
        marker = root / "ssh-called"
        ssh = root / "ssh"
        ssh.write_text(
            f"#!{sys.executable}\n"
            "import socket\nfrom pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('called')\n"
            + (
                f"with socket.create_connection(('127.0.0.1', {port}), timeout=3) as client:\n"
                "    client.sendall(b'CONNECT example.com:80 HTTP/1.1\\r\\n\\r\\n')\n"
                "    assert b'403 Forbidden' in client.recv(4096)\n"
                if check_proxy else ""
            )
        )
        ssh.chmod(0o700)
        env = dict(
            os.environ,
            PATH=str(root) + os.pathsep + os.environ["PATH"],
            TUNNEL_PYTHON_BIN=str(launcher),
            TUNNEL_REMOTE_HOST="unused-test-host",
            TUNNEL_PROXY_PORT=str(port),
            TUNNEL_LOG_FILE=str(log_path if log_path is not None else root / "connections.jsonl"),
        )
        result = subprocess.run(
            ["bash", str(REPO / "proxy-tunnel.sh")], env=env,
            capture_output=True, text=True, timeout=10, check=False,
        )
        return result, marker.exists()

    def test_slow_port_collision_never_starts_ssh(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            result, ssh_called = self.run_tunnel(directory, occupied.getsockname()[1])
            self.assertFalse(ssh_called, result.stdout + result.stderr)
            self.assertNotEqual(result.returncode, 0)

    def test_slow_successful_start_is_ready_before_ssh(self):
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            result, ssh_called = self.run_tunnel(directory, port, check_proxy=True)
            self.assertTrue(ssh_called, result.stdout + result.stderr)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            log_path = Path(directory) / "connections.jsonl"
            self.assertIn(str(log_path), result.stdout + result.stderr)
            self.assertIn(str(REPO / "docs" / "connection-log-viewer.html"), result.stdout + result.stderr)
            row, = read_log(log_path)
            self.assertEqual(row["reason"], "port_not_allowed")
            self.assertEqual(row["source_server"], "unused-test-host")

    def test_unusable_log_path_never_starts_ssh(self):
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            # A directory where a regular file is expected fails even if run as root.
            log_path = Path(directory) / "is-directory"
            log_path.mkdir()
            result, ssh_called = self.run_tunnel(directory, port, log_path=log_path)
            self.assertFalse(ssh_called, result.stdout + result.stderr)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(str(log_path), result.stderr)


if __name__ == "__main__":
    unittest.main()
