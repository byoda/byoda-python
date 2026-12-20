'''
Certificate validation profiles and validator

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from enum import Enum


class CertProfile(Enum):
    ROOT_CA = 'root-ca'
    INTERMEDIATE_CA = 'intermediate-ca'
    DATA_LEAF = 'data-leaf'
    TLS_LEAF = 'tls-leaf'
