#!/usr/bin/env python3

'''
Tests for hybrid post-quantum TLS settings in Angie configurations

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import re
import shutil
import tempfile
import unittest

from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from byoda.util.angieconfig import AngieConfig

from tests.lib.util import get_test_uuid

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
MANDATORY_CURVE: str = 'X25519MLKEM768'
OPPORTUNISTIC_CURVES: str = 'X25519MLKEM768:X25519:secp384r1'


@dataclass
class Node:
    name: str
    args: list[str] = field(default_factory=list)
    children: list['Node'] = field(default_factory=list)
    raw: str = ''
    is_block: bool = False


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    current: list[str] = []
    quote: str | None = None
    index: int = 0

    while index < len(text):
        char: str = text[index]
        if quote is not None:
            current.append(char)
            if char == '\\' and index + 1 < len(text):
                index += 1
                current.append(text[index])
            elif char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
            current.append(char)
        elif char == '#':
            while index < len(text) and text[index] != '\n':
                index += 1
            if current:
                tokens.append(''.join(current))
                current = []
            continue
        elif char.isspace():
            if current:
                tokens.append(''.join(current))
                current = []
        elif char in ('{', '}', ';'):
            if current:
                tokens.append(''.join(current))
                current = []
            tokens.append(char)
        else:
            current.append(char)
        index += 1

    if current:
        tokens.append(''.join(current))

    return tokens


def _parse_nodes(
    tokens: list[str], index: int
) -> tuple[list[Node], int]:
    nodes: list[Node] = []
    current: list[str] = []

    while index < len(tokens):
        token: str = tokens[index]
        if token == ';':
            if current:
                nodes.append(
                    Node(
                        name=current[0],
                        args=current[1:],
                        raw=' '.join(current),
                    )
                )
            current = []
            index += 1
        elif token == '{':
            name: str = current[0] if current else ''
            args: list[str] = current[1:]
            children, index = _parse_nodes(tokens, index + 1)
            nodes.append(
                Node(
                    name=name,
                    args=args,
                    children=children,
                    raw=' '.join(current),
                    is_block=True,
                )
            )
            current = []
        elif token == '}':
            index += 1
            return nodes, index
        else:
            current.append(token)
            index += 1

    return nodes, index


def _sanitize_template(text: str) -> str:
    text = re.sub(r'\{#[^\n]*', '', text)
    text = re.sub(r'\{%.*?%\}', '', text)
    text = re.sub(
        r'\{\{(.*?)\}\}',
        lambda match: (
            '__' + match.group(1).strip().replace(' ', '_') + '__'
        ),
        text,
        flags=re.DOTALL,
    )
    return text


def parse_config(text: str) -> list[Node]:
    nodes, _ = _parse_nodes(_tokenize(text), 0)
    return nodes


def walk(nodes: list[Node], name: str) -> list[Node]:
    found: list[Node] = []
    for node in nodes:
        if node.name == name:
            found.append(node)
        if node.is_block:
            found.extend(walk(node.children, name))
    return found


def direct(node: Node, name: str) -> list[Node]:
    return [
        child for child in node.children
        if child.name == name and not child.is_block
    ]


class TestAngieTlsConfig(unittest.TestCase):
    def _read(self, relative_path: str) -> str:
        return (REPO_ROOT / relative_path).read_text()

    def _render_virtualserver(
        self, directory: str, subdomain: str, **kwargs: object
    ) -> str:
        template: Path = (
            REPO_ROOT / 'podserver/files/virtualserver.conf.jinja2'
        )
        shutil.copy(
            template, Path(directory) / 'virtualserver.conf.jinja2'
        )
        common: dict[str, object] = {
            'directory': directory,
            'filename': 'virtualserver.conf',
            'identifier': get_test_uuid(),
            'subdomain': subdomain,
            'cert_filepath': '/test/cert.pem',
            'key_filepath': '/test/key.pem',
            'alias': 'some-alias?',
            'network': 'test-network',
            'public_cloud_endpoint': 'public_cloud_endpoint',
            'restricted_cloud_endpoint': 'restricted_cloud_endpoint',
            'private_cloud_endpoint': 'private_cloud_endpoint',
            'cloud': 'Azure',
            'service_id': 999,
            'port': 444,
            'public_bucket': 'public_bucket',
            'restricted_bucket': 'restricted_bucket',
            'proxy_secret': '00',
        }
        common.update(kwargs)
        angie = AngieConfig(**common)
        angie.create()
        return Path(angie.config_filepath).read_text()

    def _cert_class(self, server: Node) -> str | None:
        certificates: list[Node] = direct(server, 'ssl_certificate')
        if not certificates:
            return None
        certificate: str = certificates[0].args[0]
        if '$acme_cert' in certificate:
            return 'opportunistic'
        if 'letsencrypt' in certificate or certificate.startswith(
            '/opt/ssl/'
        ):
            return 'opportunistic'
        lowered: str = certificate.lower()
        if (
            'byoda' in lowered
            or '__root_dir__' in certificate
            or '__base_dir__' in certificate
            or '/network-' in certificate
        ):
            return 'mandatory'
        self.fail(f'Unknown certificate class for {certificate}')

    def _assert_server_directives(self, node: Node) -> None:
        nodes: list[Node] = node.children if node.is_block else [node]
        for server in walk(nodes, 'server'):
            cert_class: str | None = self._cert_class(server)
            if cert_class is None:
                continue

            protocols: list[Node] = direct(server, 'ssl_protocols')
            curves: list[Node] = direct(server, 'ssl_ecdh_curve')
            self.assertTrue(
                protocols,
                f'Missing ssl_protocols in server {server.raw}',
            )
            self.assertTrue(
                curves,
                f'Missing ssl_ecdh_curve in server {server.raw}',
            )
            protocol_args: list[str] = protocols[0].args
            curve_args: list[str] = curves[0].args

            if cert_class == 'mandatory':
                self.assertEqual(
                    protocol_args,
                    ['TLSv1.3'],
                    f'Wrong ssl_protocols in {server.raw}',
                )
                self.assertEqual(
                    curve_args,
                    [MANDATORY_CURVE],
                    f'Wrong ssl_ecdh_curve in {server.raw}',
                )
            else:
                self.assertEqual(
                    protocol_args,
                    ['TLSv1.3', 'TLSv1.2'],
                    f'Wrong ssl_protocols in {server.raw}',
                )
                self.assertEqual(
                    curve_args,
                    [OPPORTUNISTIC_CURVES],
                    f'Wrong ssl_ecdh_curve in {server.raw}',
                )

    def _assert_verify_depths(self, nodes: list[Node], label: str) -> None:
        for name in ('ssl_verify_depth', 'proxy_ssl_verify_depth'):
            for node in walk(nodes, name):
                if node.is_block:
                    continue
                self.assertEqual(
                    node.args,
                    ['3'],
                    f'{label}: {name} is {node.args}, expected 3',
                )

    def _assert_no_http_curve(self, nodes: list[Node], label: str) -> None:
        for http in walk(nodes, 'http'):
            for node in direct(http, 'ssl_ecdh_curve'):
                self.fail(
                    f'{label}: ssl_ecdh_curve at http level: {node.raw}'
                )
        for node in nodes:
            if node.name == 'ssl_ecdh_curve':
                self.fail(
                    f'{label}: top-level ssl_ecdh_curve: {node.raw}'
                )
        for node in walk(nodes, 'ssl_ecdh_curve'):
            curves: set[str] = set(node.args[0].split(':'))
            self.assertNotEqual(
                curves,
                {'secp384r1'},
                f'{label}: secp384r1-only ssl_ecdh_curve',
            )

    def test_rendered_pod_virtualservers(self) -> None:
        variants: list[tuple[str, dict[str, object]]] = [
            ('accounts', {}),
            ('members-999', {}),
            ('accounts', {'custom_domain': 'byoda.me'}),
            ('members-999', {'custom_domain': 'byoda.me'}),
            (
                'members-999',
                {'custom_domain': 'byoda.me', 'cloud': 'LOCAL'},
            ),
        ]
        for subdomain, kwargs in variants:
            with tempfile.TemporaryDirectory() as directory:
                rendered: str = self._render_virtualserver(
                    directory, subdomain, **kwargs
                )
            nodes: list[Node] = parse_config(rendered)
            self._assert_server_directives(
                Node(name='root', children=nodes, is_block=True)
            )
            self._assert_verify_depths(nodes, 'virtualserver')
            self._assert_no_http_curve(nodes, 'virtualserver')

    def test_static_server_files(self) -> None:
        paths: list[str] = [
            'svcserver/files/service.conf',
            'svcserver/files/api.conf',
            'docs/files/angie-service.conf',
            'docs/files/dirserver-angie-virtualserver.conf',
        ]
        for path in paths:
            nodes: list[Node] = parse_config(
                _sanitize_template(self._read(path))
            )
            self._assert_server_directives(
                Node(name='root', children=nodes, is_block=True)
            )
            self._assert_verify_depths(nodes, path)
            self._assert_no_http_curve(nodes, path)

    def test_documentation_directoryserver_config(self) -> None:
        text: str = self._read('docs/infrastructure/directoryserver.md')
        blocks: list[str] = re.findall(
            r'```[^\n]*\n(server \{.*?)(?:```|\Z)',
            text,
            flags=re.DOTALL,
        )
        configs: list[str] = [
            block for block in blocks if 'server {' in block
        ]
        self.assertTrue(configs, 'No Angie config block found in markdown')
        for config in configs:
            nodes: list[Node] = parse_config(config)
            self._assert_server_directives(
                Node(name='root', children=nodes, is_block=True)
            )
            self._assert_verify_depths(nodes, 'directoryserver.md')
            self._assert_no_http_curve(nodes, 'directoryserver.md')

            for server in walk(nodes, 'server'):
                for proxy_pass in direct(server, 'proxy_pass'):
                    if not proxy_pass.args[0].startswith('https://'):
                        continue
                    commands: list[Node] = direct(
                        server, 'proxy_ssl_conf_command'
                    )
                    values: list[list[str]] = [
                        command.args for command in commands
                    ]
                    self.assertIn(
                        ['Groups', MANDATORY_CURVE],
                        values,
                        'Missing mandatory-hybrid proxy_ssl_conf_command',
                    )

    def test_http_configs_and_log_formats(self) -> None:
        paths: list[str] = [
            'podserver/files/angie/angie.conf',
            'docs/files/angie.conf',
            'docs/files/angie-logging.conf',
        ]
        for path in paths:
            nodes: list[Node] = parse_config(
                _sanitize_template(self._read(path))
            )
            self._assert_no_http_curve(nodes, path)
            self._assert_verify_depths(nodes, path)
            for log_format in walk(nodes, 'log_format'):
                self.assertIn(
                    '$ssl_curve',
                    log_format.raw,
                    f'{path}: log_format lacks $ssl_curve',
                )

        # The podserver and docs logging configs must both log the curve
        for path in (
            'podserver/files/angie/angie.conf',
            'docs/files/angie-logging.conf',
        ):
            nodes = parse_config(_sanitize_template(self._read(path)))
            formats: list[Node] = walk(nodes, 'log_format')
            self.assertTrue(
                formats, f'{path}: no log_format directive found'
            )
            for log_format in formats:
                self.assertIn('$ssl_curve', log_format.raw)

    def test_api_conf_https_upstream_groups(self) -> None:
        path: str = 'svcserver/files/api.conf'
        nodes: list[Node] = parse_config(
            _sanitize_template(self._read(path))
        )
        for server in walk(nodes, 'server'):
            for proxy_pass in direct(server, 'proxy_pass'):
                if not proxy_pass.args[0].startswith('https://'):
                    continue
                commands: list[Node] = direct(
                    server, 'proxy_ssl_conf_command'
                )
                groups: list[list[str]] = [
                    command.args for command in commands
                    if command.args and command.args[0] == 'Groups'
                ]
                self.assertTrue(
                    groups,
                    'https proxy_pass lacks proxy_ssl_conf_command Groups',
                )

    def test_dockerfile_base(self) -> None:
        dockerfile: str = self._read('Dockerfile-angie')
        from_lines: list[str] = [
            line.strip() for line in dockerfile.splitlines()
            if line.strip().startswith('FROM ')
        ]
        # Angie's own Ubuntu image, pinned to a version, with an OpenSSL
        # that supports X25519MLKEM768
        self.assertEqual(
            from_lines[0], 'FROM docker.angie.software/angie:1.12.7-ubuntu'
        )


if __name__ == '__main__':
    unittest.main()
