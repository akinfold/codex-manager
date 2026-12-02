"""Bounded HTTPS CONNECT proxy and loopback bridge for a network namespace."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import os
import re
import socket
import stat
from contextlib import suppress
from pathlib import Path

HEADER_LIMIT = 16384
HEADER_TIMEOUT = 10
CONNECT_TIMEOUT = 10
IDLE_TIMEOUT = 60
SESSION_TIMEOUT = 600
MAX_CONNECTIONS = 32
CHUNK_SIZE = 16384
DENIED_IPV6 = tuple(ipaddress.ip_network(value) for value in (
    '64:ff9b::/96', '64:ff9b:1::/48', '2001::/32', '2002::/16',
))


class Denied(ValueError):
    pass


def canonical_host(host: str) -> str:
    if not host or len(host) > 253 or not host.isascii() or '%' in host:
        raise Denied('Invalid host')
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    # Reject numeric aliases accepted by inet_aton or NSS, such as 127.1.
    if re.fullmatch(r'[0-9.]+', host) or host.lower().startswith('0x'):
        raise Denied('Noncanonical address')
    if host.endswith('.'):
        raise Denied('Noncanonical host')
    labels = host.lower().split('.')
    if len(labels) < 2 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', item) for item in labels):
        raise Denied('Invalid hostname')
    if labels[-1] in {'localhost', 'local', 'internal', 'home', 'lan', 'onion', 'invalid', 'test'}:
        raise Denied('Local hostname')
    return '.'.join(labels)


def public_address(value: str, denied_networks=()):
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise Denied('Invalid address') from exc
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified):
        raise Denied('Nonpublic address')
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None or any(address in net for net in DENIED_IPV6):
            raise Denied('Translated address')
    if any(address.version == net.version and address in net for net in denied_networks):
        raise Denied('Protected network')
    return address


def parse_connect(header: bytes) -> str:
    try:
        lines = header.decode('ascii').split('\r\n')
        method, authority, version = lines[0].split(' ')
    except (UnicodeDecodeError, ValueError) as exc:
        raise Denied('Malformed request') from exc
    if method != 'CONNECT' or version not in {'HTTP/1.0', 'HTTP/1.1'}:
        raise Denied('Unsupported request')
    if authority.startswith('['):
        match = re.fullmatch(r'\[([0-9a-fA-F:]+)\]:443', authority)
    else:
        match = re.fullmatch(r'([^:/@?#\\]+):443', authority)
    if match is None:
        raise Denied('HTTPS port required')
    for line in lines[1:-2]:
        if not line or line[0].isspace() or ':' not in line:
            raise Denied('Malformed header')
        name, value = line.split(':', 1)
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise Denied('Malformed header')
        if any(ord(char) < 32 and char != '\t' or ord(char) == 127 for char in value):
            raise Denied('Malformed header')
        if name.lower() in {'content-length', 'transfer-encoding'}:
            raise Denied('Request body unsupported')
    return canonical_host(match.group(1))


async def resolve_public(host: str, denied_networks=()):
    host = canonical_host(host)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        answers = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
            host, 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP, flags=socket.AI_CANONNAME), CONNECT_TIMEOUT)
        if not answers:
            raise Denied('No addresses')
        addresses = []
        for family, kind, protocol, alias, sockaddr in answers:
            if family not in {socket.AF_INET, socket.AF_INET6} or kind != socket.SOCK_STREAM:
                raise Denied('Unsupported address')
            if alias:
                canonical_host(alias)
            if sockaddr[1] != 443 or (family == socket.AF_INET6 and (sockaddr[2] or sockaddr[3])):
                raise Denied('Scoped address')
            address = public_address(sockaddr[0], denied_networks)
            if (address.version == 4) != (family == socket.AF_INET):
                raise Denied('Address family mismatch')
            addresses.append(address)
        return addresses[0]
    return public_address(host, denied_networks)


async def connect_numeric(address):
    family = socket.AF_INET if address.version == 4 else socket.AF_INET6
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        # A numeric sockaddr prevents a second DNS lookup after validation.
        await asyncio.wait_for(asyncio.get_running_loop().sock_connect(
            sock, (str(address), 443)), CONNECT_TIMEOUT)
        return await asyncio.open_connection(sock=sock, limit=HEADER_LIMIT)
    except BaseException:
        sock.close()
        raise


async def close_writer(writer):
    writer.close()
    with suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), 2)


async def relay(left_reader, left_writer, right_reader, right_writer):
    async def pump(reader, writer):
        while True:
            data = await asyncio.wait_for(reader.read(CHUNK_SIZE), IDLE_TIMEOUT)
            if not data:
                if writer.can_write_eof():
                    writer.write_eof()
                    await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)
                return
            writer.write(data)
            await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)

    tasks = [asyncio.create_task(pump(left_reader, right_writer)),
             asyncio.create_task(pump(right_reader, left_writer))]
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), SESSION_TIMEOUT)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class Proxy:
    def __init__(self, denied_networks=(), max_connections=MAX_CONNECTIONS):
        self.denied_networks = tuple(denied_networks)
        self.max_connections = max_connections
        self.active = 0

    async def handle(self, reader, writer):
        if self.active >= self.max_connections:
            await close_writer(writer)
            return
        self.active += 1
        remote_writer = None
        established = False
        try:
            header = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), HEADER_TIMEOUT)
            if len(header) > HEADER_LIMIT:
                raise Denied('Header too large')
            address = await resolve_public(parse_connect(header), self.denied_networks)
            remote_reader, remote_writer = await connect_numeric(address)
            writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            await asyncio.wait_for(writer.drain(), HEADER_TIMEOUT)
            established = True
            await relay(reader, writer, remote_reader, remote_writer)
        except (Denied, OSError, ValueError, asyncio.TimeoutError,
                asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            if not established:
                with suppress(Exception):
                    writer.write(b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                    await asyncio.wait_for(writer.drain(), HEADER_TIMEOUT)
        finally:
            if remote_writer is not None:
                await close_writer(remote_writer)
            await close_writer(writer)
            self.active -= 1


class Bridge:
    def __init__(self, socket_path: str, max_connections=MAX_CONNECTIONS):
        self.socket_path = socket_path
        self.max_connections = max_connections
        self.active = 0

    async def handle(self, reader, writer):
        if self.active >= self.max_connections:
            await close_writer(writer)
            return
        self.active += 1
        remote_writer = None
        try:
            remote_reader, remote_writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.socket_path, limit=HEADER_LIMIT), CONNECT_TIMEOUT)
            await relay(reader, writer, remote_reader, remote_writer)
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            if remote_writer is not None:
                await close_writer(remote_writer)
            await close_writer(writer)
            self.active -= 1


async def start_proxy(socket_path: str, denied_networks=()):
    path = Path(socket_path)
    if not path.is_absolute():
        raise ValueError('Socket path must be absolute')
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) & 0o027:
        raise ValueError('Socket parent must be an owned directory with mode 0750 or stricter')
    # Never unlink an existing socket: another instance may still own it.
    if path.exists() or path.is_symlink():
        raise ValueError('Socket path already exists')
    proxy = Proxy(denied_networks)
    old_umask = os.umask(0o117)
    try:
        server = await asyncio.start_unix_server(proxy.handle, path=socket_path, limit=HEADER_LIMIT)
    finally:
        os.umask(old_umask)
    os.chmod(socket_path, 0o660)
    return server


async def start_bridge(socket_path: str, port: int):
    if not 0 <= port <= 65535:
        raise ValueError('Invalid port')
    bridge = Bridge(socket_path)
    return await asyncio.start_server(bridge.handle, host='127.0.0.1', port=port, limit=HEADER_LIMIT)


async def main_async(args):
    if args.command == 'proxy':
        networks = [ipaddress.ip_network(value, strict=True) for value in args.deny_network]
        server = await start_proxy(args.socket, networks)
    else:
        server = await start_bridge(args.socket, args.port)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)
    proxy = subparsers.add_parser('proxy')
    proxy.add_argument('--socket', required=True)
    proxy.add_argument('--deny-network', action='append', default=[])
    bridge = subparsers.add_parser('bridge')
    bridge.add_argument('--socket', required=True)
    bridge.add_argument('--port', required=True, type=int)
    args = parser.parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError):
        parser.exit(1, 'Egress service failed to start.\n')


if __name__ == '__main__':
    main()
