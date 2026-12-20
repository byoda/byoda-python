#!/usr/bin/env python3

'''
Creates certitificates:
- root CA
- accounts CA
- services CA

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2021, 2022, 2023, 2024, 2025, 2026
:license    : GPLv3
'''

import sys
import os
import shutil
import asyncio
import hashlib
import argparse
from logging import Logger

from cryptography.hazmat.primitives import serialization

from byoda.datamodel.network import Network

from byoda.secrets.networkrootca_secret import NetworkRootCaSecret

from byoda.util.paths import Paths
from byoda.util.logger import Logger as ByodaLogger

from byoda import config

_LOGGER: Logger | None = None

_ROOT_DIR: str = os.environ['HOME'] + '/.byoda'


async def main(argv) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--debug', '-d', action='store_true', default=True)
    parser.add_argument('--verbose', '-v', action='store_true', default=False)
    parser.add_argument('--network', '-n', type=str, default='testdomain.com')
    parser.add_argument('--root-directory', '-r', type=str, default=_ROOT_DIR)
    parser.add_argument('--password', '-p', type=str, default='byoda')
    parser.add_argument(
        '--new-root', action='store_true', default=False,
        help='create a new network root CA, skipping the root CA pin'
    )
    args: argparse.Namespace = parser.parse_args()

    config.load_root_ca_pin_overrides()

    global _LOGGER
    _LOGGER = ByodaLogger.getLogger(
        argv[0], debug=args.debug, verbose=args.verbose,
        json_out=False
    )

    root_dir: str = args.root_directory
    if (args.new_root and root_dir.startswith('/tmp')
            and os.path.exists(root_dir)):
        _LOGGER.debug(f'Wiping temporary root directory: {root_dir}')
        shutil.rmtree(root_dir)

    paths: Paths = Paths(
        network=args.network, root_directory=root_dir
    )
    root_ca: NetworkRootCaSecret = NetworkRootCaSecret(paths=paths)
    if not args.new_root and not await root_ca.cert_file_exists():
        raise ValueError(
            f'Refusing to create a new network root CA for {args.network} '
            f'without --new-root'
        )

    _LOGGER.debug(
        f'Creating root CA cert and private key under {args.root_directory}'
    )
    network: Network = await Network.create(
        args.network, root_dir, args.password, renew=True
    )
    if args.new_root:
        root_der: bytes = network.root_ca.cert.public_bytes(
            serialization.Encoding.DER
        )
        fingerprint: str = hashlib.sha384(root_der).hexdigest()
        print(f'root CA SHA-384 fingerprint: {fingerprint}')


if __name__ == '__main__':
    asyncio.run(main(sys.argv))
