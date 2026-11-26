"""Run independent SSH reverse tunnels from a list of destinations."""

from __future__ import annotations

import argparse
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

from http_connect_proxy import (
    ConnectionLog,
    ThreadedProxy,
    connection_log_path,
    print_log_paths,
)

STARTUP_TIMEOUT = 30


def read_targets(path: Path) -> list[tuple[str, str]]:
    targets = {}
    with path.open(encoding="utf-8-sig") as lines:
        for number, line in enumerate(lines, 1):
            target = line.strip()
            if not target or target.startswith("#"):
                continue
            user, separator, host = target.rpartition("@")
            valid_user = not separator or re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user)
            if valid_user and valid_host(host):
                targets[target] = host
                continue
            raise ValueError(f"{path}:{number}: expected an IP, SSH alias, or user@host")
    if not targets:
        raise ValueError(f"{path}: no SSH destinations")
    return list(targets.items())


def valid_host(host: str) -> bool:
    if ":" in host or ("." in host and all(character in "0123456789." for character in host)):
        try:
            ip_address(host)
        except ValueError:
            return False
        return re.fullmatch(r"[A-Za-z0-9_.:%-]+", host) is not None
    return re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", host) is not None


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@dataclass
class Tunnel:
    target: str
    local_port: int
    control_path: Path
    error_path: Path
    resources: ExitStack
    master: subprocess.Popen
    deadline: float
    forward: subprocess.Popen | None = None
    ready: bool = False

    def update(self, remote_port: int) -> bool:
        master_status = self.master.poll()
        if master_status is not None:
            message = "Disconnected" if self.ready else "SSH startup failed"
            self.report(f"{message} (exit {master_status})")
            return False
        if self.ready:
            return True
        if time.monotonic() >= self.deadline:
            self.report("SSH forwarding did not become ready before timeout")
            return False
        if self.forward is None:
            if self.control_path.exists():
                mapping = f"127.0.0.1:{remote_port}:127.0.0.1:{self.local_port}"
                self.forward = start_ssh(
                    self.target, self.control_path, self.error_path,
                    ["-F", "/dev/null", "-O", "forward", "-R", mapping],
                )
                self.resources.callback(stop_process, self.forward)
            return True
        status = self.forward.poll()
        if status is None:
            return True
        if status != 0:
            self.report(f"Remote forwarding failed (exit {status})")
            return False
        self.ready = True
        print(f"[{self.target}] Ready at http://127.0.0.1:{remote_port}", flush=True)
        return True

    def report(self, message: str) -> None:
        print(f"[{self.target}] {message}", file=sys.stderr, flush=True)
        with self.error_path.open("rb") as errors:
            errors.seek(max(0, self.error_path.stat().st_size - 4096))
            for line in errors.read().decode(errors="replace").splitlines():
                print(f"[{self.target}] {line}", file=sys.stderr, flush=True)


def start_ssh(
    target: str, control_path: Path, error_path: Path, options: list[str],
) -> subprocess.Popen:
    with error_path.open("ab") as errors:
        return subprocess.Popen(
            ["ssh", *options, "-S", str(control_path), "--", target],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
        )


def start_tunnel(target: str, host: str, base: Path, log: ConnectionLog) -> Tunnel:
    control_path = base.with_suffix(".sock")
    error_path = base.with_suffix(".stderr")
    with ExitStack() as resources:
        server = resources.enter_context(
            ThreadedProxy(("127.0.0.1", 0), log, source_server=host)
        )
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        resources.callback(server.shutdown)
        # Use a private master. Request the remote forward separately so its exit
        # status confirms the bind (a running SSH process is not a readiness check).
        master = start_ssh(target, control_path, error_path, [
            "-M", "-N", "-T", "-o", "BatchMode=yes", "-o", "ControlPersist=no",
            "-o", "ForkAfterAuthentication=no", "-o", "ClearAllForwardings=yes",
            "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
        ])
        resources.callback(stop_process, master)
        return Tunnel(
            target, server.server_address[1], control_path, error_path,
            resources.pop_all(), master, time.monotonic() + STARTUP_TIMEOUT,
        )


def run_batch(targets: list[tuple[str, str]], remote_port: int, log: ConnectionLog) -> int:
    stop_signal = 0

    def request_stop(signum, frame):
        nonlocal stop_signal
        stop_signal = signum

    with ExitStack() as resources:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous = signal.signal(signum, request_stop)
            resources.callback(signal.signal, signum, previous)
        # A short, private directory fits the Unix-domain socket path limit.
        directory = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="vpn-", dir="/tmp")))
        active = []
        print("Press Ctrl+C to stop all tunnels.", flush=True)
        for index, (target, host) in enumerate(targets):
            if stop_signal:
                break
            print(f"[{target}] Starting SSH", flush=True)
            try:
                tunnel = start_tunnel(target, host, directory / str(index), log)
            except OSError as exc:
                print(f"[{target}] Could not start tunnel: {exc}", file=sys.stderr, flush=True)
                continue
            resources.callback(tunnel.resources.close)
            active.append(tunnel)

        while active and not stop_signal:
            remaining = []
            for tunnel in active:
                try:
                    if tunnel.update(remote_port):
                        remaining.append(tunnel)
                        continue
                except OSError as exc:
                    print(f"[{tunnel.target}] SSH forwarding error: {exc}", file=sys.stderr, flush=True)
                tunnel.resources.close()
            active = remaining
            if active:
                time.sleep(0.05)
        return 128 + stop_signal if stop_signal else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("hosts_file", type=Path)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        targets = read_targets(args.hosts_file)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    path = connection_log_path()
    with ExitStack() as resources:
        try:
            log = resources.enter_context(ConnectionLog(path))
        except OSError as exc:
            parser.exit(1, f"Could not open connection log {path}: {exc}\n")
        print_log_paths(path)
        return run_batch(targets, args.port, log)


if __name__ == "__main__":
    sys.exit(main())
