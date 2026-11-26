#!/usr/bin/env python3
"""Loopback-only CONNECT proxy for any destination on port 443."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import select
import socket
import socketserver
import stat
import sys
import threading
from contextlib import ExitStack
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import final

MAX_HEADER = 64 * 1024
DEFAULT_LOG_FILE = "~/.local/state/vpn-proxy-tunnel/connections.jsonl"
LOG_VIEWER = Path(__file__).resolve().parent / "docs" / "connection-log-viewer.html"


def connection_log_path() -> Path:
    return Path(os.environ.get("TUNNEL_LOG_FILE") or DEFAULT_LOG_FILE).expanduser().absolute()


def print_log_paths(path: Path) -> None:
    print(f"Connection log: {path}\nLog viewer: {LOG_VIEWER}", file=sys.stderr, flush=True)


def loggable_host(host: str | None) -> str | None:
    """Only record hostnames and address literals, never raw URLs or userinfo."""
    if not host or not re.fullmatch(r"[A-Za-z0-9._:%\[\]-]+", host):
        return None
    if ":" in host:
        try:
            ipaddress.IPv6Address(host.removeprefix("[").removesuffix("]"))
        except ValueError:
            return None
    return host


@final
class ConnectionLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None
        self._lock = threading.Lock()
        self._needs_newline = False

    def __enter__(self) -> ConnectionLog:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("connection log must be a regular file")
            os.fchmod(fd, 0o600)
            # Preserve the next record if a previous writer left a torn last line.
            self._needs_newline = info.st_size > 0 and os.pread(fd, 1, info.st_size - 1) != b"\n"
        except OSError:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None

    def record(
        self, status: HTTPStatus, reason: str, host: str | None, port: int | None, ip: str | None,
        *, source_server: str | None = None,
    ) -> None:
        if status == HTTPStatus.OK:
            result = "success"
        elif status >= 500 or status == HTTPStatus.REQUEST_TIMEOUT:
            result = "failure"
        else:
            result = "denied"
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "host": loggable_host(host),
            "port": port,
            "ip": ip,
            "status": status.value,
            "result": result,
            "reason": reason,
        }
        if source_server is not None:
            event["source_server"] = source_server
        line = (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            with self._lock:
                if self._fd is None:
                    return
                if self._needs_newline:
                    line = b"\n" + line
                # A single append also keeps different tunnel processes' lines separate.
                if os.write(self._fd, line) != len(line):
                    self._needs_newline = True
                    raise OSError("incomplete write")
                self._needs_newline = False
        except OSError as exc:
            print(f"Could not write connection log {self.path}: {exc}", file=sys.stderr, flush=True)


class ConnectHandler(socketserver.BaseRequestHandler):
    def respond(
        self, status: HTTPStatus, reason: str, host: str | None = None,
        port: int | None = None, ip: str | None = None,
    ) -> bool:
        self.server.connection_log.record(
            status, reason, host, port, ip, source_server=self.server.source_server,
        )
        phrase = "Connection Established" if status == HTTPStatus.OK else status.phrase
        try:
            self.request.sendall(f"HTTP/1.1 {status.value} {phrase}\r\n\r\n".encode("ascii"))
        except OSError:
            return False
        return True

    def handle(self) -> None:
        client = self.request
        client.settimeout(15)
        header = bytearray()
        while True:
            try:
                chunk = client.recv(4096)
            except socket.timeout:
                if header:
                    self.respond(HTTPStatus.REQUEST_TIMEOUT, "header_timeout")
                return
            except OSError:
                return
            if not chunk:
                return
            search_from = max(0, len(header) - 3)
            header.extend(chunk)
            delimiter = header.find(b"\r\n\r\n", search_from)
            if delimiter >= 0 and delimiter + 4 <= MAX_HEADER:
                break
            if len(header) >= MAX_HEADER:
                self.respond(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "header_too_large")
                return

        first_line = bytes(header).split(b"\r\n", 1)[0]
        parts = first_line.split()
        if len(parts) != 3:
            self.respond(HTTPStatus.METHOD_NOT_ALLOWED, "invalid_request")
            return
        if parts[0].upper() != b"CONNECT":
            self.respond(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
            return

        try:
            authority = parts[1].decode("ascii")
        except UnicodeDecodeError:
            self.respond(HTTPStatus.BAD_REQUEST, "invalid_request")
            return
        host, separator, port_text = authority.rpartition(":")
        if not separator or not host:
            self.respond(HTTPStatus.BAD_REQUEST, "invalid_request")
            return

        try:
            port = int(port_text)
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self.respond(HTTPStatus.BAD_GATEWAY, "invalid_port", host)
            return
        if port != 443:
            self.respond(HTTPStatus.FORBIDDEN, "port_not_allowed", host, port)
            return
        try:
            upstream = socket.create_connection((host, port), timeout=15)
        except socket.gaierror:
            self.respond(HTTPStatus.BAD_GATEWAY, "dns_error", host, port)
            return
        except (OSError, ValueError):
            self.respond(HTTPStatus.BAD_GATEWAY, "connect_error", host, port)
            return

        with upstream:
            try:
                peer = upstream.getpeername()
            except OSError:
                peer = None
            ip = peer[0] if isinstance(peer, tuple) else None
            if not self.respond(HTTPStatus.OK, "connected", host, port, ip):
                return
            sockets = (client, upstream)
            other = {client: upstream, upstream: client}
            for connection in sockets:
                connection.setblocking(False)
            readers = set(sockets)
            pending = {connection: bytearray() for connection in sockets}
            pending[upstream].extend(header[delimiter + 4:])
            try:
                while readers or any(pending.values()):
                    # Bound buffering independently in each direction. A blocked
                    # upload must not prevent an upstream response from flowing.
                    readable, writable, exceptional = select.select(
                        [source for source in readers if len(pending[other[source]]) < 65536],
                        [destination for destination in sockets if pending[destination]],
                        sockets,
                    )
                    if exceptional:
                        return
                    for destination in writable:
                        try:
                            sent = destination.send(pending[destination])
                        except BlockingIOError:
                            continue
                        if not sent:
                            return
                        del pending[destination][:sent]
                        source = other[destination]
                        if not pending[destination] and source not in readers:
                            destination.shutdown(socket.SHUT_WR)
                    for source in readable:
                        destination = other[source]
                        try:
                            data = source.recv(65536 - len(pending[destination]))
                        except BlockingIOError:
                            continue
                        if data:
                            pending[destination].extend(data)
                        else:
                            readers.remove(source)
                            if not pending[destination]:
                                destination.shutdown(socket.SHUT_WR)
            except OSError:
                # Connection resets and broken pipes terminate only this tunnel.
                return


class ThreadedProxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], connection_log: ConnectionLog, *,
        source_server: str | None = None,
    ) -> None:
        self.connection_log = connection_log
        self.source_server = source_server
        super().__init__(address, ConnectHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", nargs="?", type=int, default=65080)
    parser.add_argument("--ready-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--source-server", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    log_path = connection_log_path()
    source_server = loggable_host(args.source_server.rsplit("@", 1)[-1])
    with ExitStack() as resources:
        try:
            log = resources.enter_context(ConnectionLog(log_path))
        except OSError as exc:
            parser.exit(1, f"Could not open connection log {log_path}: {exc}\n")
        try:
            server = resources.enter_context(
                ThreadedProxy(("127.0.0.1", args.port), log, source_server=source_server)
            )
        except OSError as exc:
            parser.exit(1, f"Could not start proxy: {exc}\n")
        print_log_paths(log_path)
        if args.ready_file is not None:
            args.ready_file.write_text("ready\n", encoding="ascii")
        server.serve_forever()


if __name__ == "__main__":
    main()
