import asyncio
import ipaddress
import os
import socket
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_manager import browser_egress as egress


class AddressTests(unittest.TestCase):
    def test_denies_nonpublic_and_translated_addresses(self):
        for value in ('0.0.0.0', '127.0.0.1', '10.0.0.1', '172.16.0.1',
                      '192.168.1.1', '169.254.169.254', '100.64.0.1',
                      '192.0.2.1', '198.18.0.1', '224.0.0.1', '240.0.0.1',
                      '::', '::1', 'fe80::1', 'fc00::1', 'ff02::1',
                      '2001:db8::1', '::ffff:8.8.8.8', '64:ff9b::808:808',
                      '2002:0808:0808::1', '2001::1'):
            with self.subTest(value=value), self.assertRaises(egress.Denied):
                egress.public_address(value)

    def test_accepts_public_and_enforces_protected_networks(self):
        self.assertEqual(str(egress.public_address('8.8.8.8')), '8.8.8.8')
        self.assertEqual(str(egress.public_address('2606:4700:4700::1111')),
                         '2606:4700:4700::1111')
        with self.assertRaises(egress.Denied):
            egress.public_address('8.8.8.8', (ipaddress.ip_network('8.8.8.0/24'),))

    def test_rejects_noncanonical_hosts_and_alias_syntax(self):
        for value in ('127.1', '2130706433', '0x7f000001', '0177.0.0.1',
                      'localhost', 'host.local', 'host.internal', 'example.com.',
                      'example..com', 'user@example.com', 'fe80::1%lo0',
                      '-bad.example', 'éxample.com'):
            with self.subTest(value=value), self.assertRaises(egress.Denied):
                egress.canonical_host(value)
        self.assertEqual(egress.canonical_host('EXAMPLE.COM'), 'example.com')

    def test_connect_parser_rejects_http_methods_ports_and_ambiguous_headers(self):
        for value in (b'GET http://example.com/ HTTP/1.1\r\n\r\n',
                      b'CONNECT example.com:80 HTTP/1.1\r\n\r\n',
                      b'CONNECT example.com:0443 HTTP/1.1\r\n\r\n',
                      b'CONNECT user@example.com:443 HTTP/1.1\r\n\r\n',
                      b'CONNECT example.com:443 HTTP/1.1\r\n folded: x\r\n\r\n',
                      b'CONNECT example.com:443 HTTP/1.1\r\nContent-Length: 1\r\n\r\n',
                      b'CONNECT example.com:443 HTTP/1.1\r\nX: \x00\r\n\r\n'):
            with self.subTest(value=value), self.assertRaises(egress.Denied):
                egress.parse_connect(value)
        self.assertEqual(egress.parse_connect(
            b'CONNECT [2606:4700:4700::1111]:443 HTTP/1.1\r\n\r\n'),
            '2606:4700:4700::1111')


class ResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_mixed_answers_and_local_nss_alias(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                  'example.com', ('8.8.8.8', 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                   '', ('127.0.0.1', 443))
        loop = asyncio.get_running_loop()
        for answers in ([public, private], [public[:3] + ('host.local', public[4])]):
            with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=answers)):
                with self.assertRaises(egress.Denied):
                    await egress.resolve_public('example.com')

    async def test_all_answers_are_checked_and_only_numeric_address_returned(self):
        answers = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                    'cdn.example.net', ('8.8.8.8', 443)),
                   (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                    '', ('2606:4700:4700::1111', 443, 0, 0))]
        loop = asyncio.get_running_loop()
        with patch.object(loop, 'getaddrinfo', AsyncMock(return_value=answers)) as resolver:
            self.assertEqual(await egress.resolve_public('example.com'),
                             ipaddress.ip_address('8.8.8.8'))
            resolver.assert_awaited_once()
        with patch.object(loop, 'getaddrinfo', AsyncMock()) as resolver:
            await egress.resolve_public('8.8.8.8')
            resolver.assert_not_awaited()

    async def test_numeric_connection_has_no_hostname_lookup(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, 'sock_connect', AsyncMock()) as connect, \
                patch.object(loop, 'getaddrinfo', AsyncMock()) as resolver, \
                patch.object(egress.asyncio, 'open_connection', AsyncMock(return_value=('reader', 'writer'))):
            await egress.connect_numeric(ipaddress.ip_address('8.8.8.8'))
            sock, destination = connect.call_args.args
            self.assertEqual(destination, ('8.8.8.8', 443))
            resolver.assert_not_awaited()
            sock.close()


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        os.chmod(self.directory.name, 0o750)
        self.path = str(Path(self.directory.name) / 'proxy.sock')
        self.servers = []

    async def asyncTearDown(self):
        for server in self.servers:
            server.close()
            await server.wait_closed()
        self.directory.cleanup()

    async def test_socket_permissions_and_unsafe_parents(self):
        server = await egress.start_proxy(self.path)
        self.servers.append(server)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o660)
        with self.assertRaises(ValueError):
            await egress.start_proxy(self.path)
        os.chmod(self.directory.name, 0o777)
        with self.assertRaises(ValueError):
            await egress.start_proxy(str(Path(self.directory.name) / 'other.sock'))

    async def request(self, data):
        reader, writer = await asyncio.open_unix_connection(self.path)
        writer.write(data)
        await writer.drain()
        result = await asyncio.wait_for(reader.read(), 2)
        await egress.close_writer(writer)
        return result

    async def test_private_destination_and_http_denied_without_connecting(self):
        self.servers.append(await egress.start_proxy(self.path))
        with patch.object(egress, 'connect_numeric', AsyncMock()) as connect:
            for data in (b'CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n',
                         b'GET http://example.com HTTP/1.1\r\n\r\n',
                         b'CONNECT 169.254.169.254:443 HTTP/1.1\r\n\r\n'):
                self.assertIn(b'403 Forbidden', await self.request(data))
            connect.assert_not_awaited()

    async def test_oversized_headers_and_deadlines(self):
        self.servers.append(await egress.start_proxy(self.path))
        self.assertIn(b'403 Forbidden', await self.request(b'X' * (egress.HEADER_LIMIT + 10) + b'\r\n\r\n'))
        with patch.object(egress, 'HEADER_TIMEOUT', 0.02):
            self.assertIn(b'403 Forbidden', await self.request(b'CONNECT '))

    async def test_connection_limit_rejects_excess_clients(self):
        proxy = egress.Proxy(max_connections=1)
        self.servers.append(await asyncio.start_unix_server(proxy.handle, path=self.path))
        first_reader, first_writer = await asyncio.open_unix_connection(self.path)
        first_writer.write(b'CONNECT ')
        await first_writer.drain()
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await egress.close_writer(writer)
        first_writer.write_eof()
        await asyncio.wait_for(first_reader.read(), 2)
        await egress.close_writer(first_writer)

    async def test_bridge_binds_only_loopback_and_forwards_bytes(self):
        async def echo(reader, writer):
            while data := await reader.read(1024):
                writer.write(data)
                await writer.drain()
            await egress.close_writer(writer)

        self.servers.append(await asyncio.start_unix_server(echo, path=self.path))
        bridge = await egress.start_bridge(self.path, 0)
        self.servers.append(bridge)
        self.assertTrue(all(sock.getsockname()[0] == '127.0.0.1' for sock in bridge.sockets))
        reader, writer = await asyncio.open_connection(*bridge.sockets[0].getsockname())
        writer.write(b'opaque tunnel bytes')
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(19), 2), b'opaque tunnel bytes')
        writer.write_eof()
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        await egress.close_writer(writer)

    async def test_connect_tunnel_uses_validated_numeric_destination(self):
        async def echo(reader, writer):
            data = await reader.read(1024)
            writer.write(data)
            await writer.drain()
            await egress.close_writer(writer)

        remote = await asyncio.start_server(echo, '127.0.0.1', 0)
        self.servers.append(remote)
        remote_port = remote.sockets[0].getsockname()[1]
        self.servers.append(await egress.start_proxy(self.path))

        async def connection(address):
            self.assertEqual(address, ipaddress.ip_address('8.8.8.8'))
            return await asyncio.open_connection('127.0.0.1', remote_port)

        with patch.object(egress, 'connect_numeric', side_effect=connection):
            reader, writer = await asyncio.open_unix_connection(self.path)
            writer.write(b'CONNECT 8.8.8.8:443 HTTP/1.1\r\n\r\n')
            await writer.drain()
            self.assertEqual(await reader.readuntil(b'\r\n\r\n'),
                             b'HTTP/1.1 200 Connection Established\r\n\r\n')
            writer.write(b'tunnel')
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(6), 2), b'tunnel')
            await egress.close_writer(writer)


if __name__ == '__main__':
    unittest.main()
