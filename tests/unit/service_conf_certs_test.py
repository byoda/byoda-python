#!/usr/bin/env python3

'''
Checks that the member-certs and app-certs locations of the angie template
for the service server map the download URLs in byoda.util.paths to the
files the service server writes.

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021-2026
:license    : GPLv3
'''

import re
import unittest

from urllib.parse import urlparse

from byoda.util.paths import Paths

TEMPLATE: str = 'svcserver/files/service.conf'
BASE_DIR: str = '/opt/byoda'
SERVICE_ID: int = 16384
NETWORK: str = 'byoda.net'
MEMBER_ID: str = '3c8f0d1e-9b2a-4c6d-8e7f-0a1b2c3d4e5f'
APP_ID: str = 'a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d'

LOCATION_RE: re.Pattern = re.compile(
    r'location ~ "(?P<regex>[^"]+)" \{(?:(?!location).)*?'
    r'alias (?P<alias>[^;]+);',
    flags=re.DOTALL,
)


def _render(text: str) -> str:
    return (
        text.replace('{{ BASE_DIR }}', BASE_DIR)
        .replace('{{ SERVICE_ID }}', str(SERVICE_ID))
        .replace('{{ network }}', NETWORK)
    )


def _resolve(locations: list[tuple[str, str]], uri: str) -> str | None:
    '''
    Returns the file that angie would serve for the URI, or None
    '''

    for regex, alias in locations:
        match: re.Match | None = re.match(
            regex.replace('(?<', '(?P<'), uri
        )
        if match:
            return re.sub(
                r'\$(\w+)', lambda m: match.group(m.group(1)), alias
            )

    return None


class TestServiceConfCerts(unittest.TestCase):
    def setUp(self) -> None:
        with open(TEMPLATE) as file_desc:
            text: str = _render(file_desc.read())

        self.locations: list[tuple[str, str]] = [
            (m.group('regex'), m.group('alias'))
            for m in LOCATION_RE.finditer(text)
            if m.group('regex').startswith(('^/member-certs', '^/app-certs'))
        ]
        self.assertTrue(self.locations)

        self.service_dir: str = f'{BASE_DIR}/service-{SERVICE_ID}'

    def _url_path(self, template: str, **kwargs) -> str:
        url: str = template.format(
            network=NETWORK, service_id=SERVICE_ID, **kwargs
        )
        return urlparse(url).path

    def _file(self, template: str, **kwargs) -> str:
        filepath: str = template.format(
            network=NETWORK, service_id=SERVICE_ID, **kwargs
        )
        return f'{self.service_dir}/{filepath}'

    def test_member_data_cert(self) -> None:
        uri: str = self._url_path(
            Paths.SERVICE_MEMBER_DATACERT_DOWNLOAD, member_id=MEMBER_ID
        )
        self.assertEqual(
            _resolve(self.locations, uri),
            self._file(Paths.SERVICE_MEMBER_DATACERT_FILE, member_id=MEMBER_ID)
        )

    def test_member_cert(self) -> None:
        uri: str = self._url_path(
            Paths.SERVICE_MEMBER_CERT_DOWNLOAD, member_id=MEMBER_ID
        )
        self.assertEqual(
            _resolve(self.locations, uri),
            self._file(Paths.SERVICE_MEMBER_CERT_FILE, member_id=MEMBER_ID)
        )

    def test_app_cert(self) -> None:
        uri: str = self._url_path(Paths.APP_CERT_DOWNLOAD, app_id=APP_ID)
        self.assertEqual(
            _resolve(self.locations, uri),
            self._file(Paths.APP_CERT_FILE, app_id=APP_ID)
        )

    def test_app_data_cert(self) -> None:
        uri: str = self._url_path(Paths.APP_DATACERT_DOWNLOAD, app_id=APP_ID)
        self.assertEqual(
            _resolve(self.locations, uri),
            self._file(Paths.APP_DATA_CERT_FILE, app_id=APP_ID)
        )

    def test_other_files_not_served(self) -> None:
        uris: list[str] = [
            '/member-certs/membersdb.json',
            '/member-certs/../service-contract.json',
            f'/member-certs/member-data-{MEMBER_ID}-cert.pem.bak',
            f'/app-certs/app-{APP_ID}-cert.pem',
            f'/app-certs/apps-{APP_ID}-key.pem',
            '/app-certs/apps-..%2f..%2fprivate-cert.pem',
        ]
        for uri in uris:
            self.assertIsNone(_resolve(self.locations, uri), uri)


if __name__ == '__main__':
    unittest.main()
