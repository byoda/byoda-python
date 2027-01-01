'''
Hashing of the password of the pod account

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

from passlib.context import CryptContext
from passlib.hash import argon2

PASSWORD_CONTEXT = CryptContext(schemes=['argon2'], deprecated='auto')


def get_password_hash(secret: str) -> str:
    '''
    Gets the argon2 hash for a configured password

    :param secret: either the password or its argon2 hash
    :raises: ValueError if the secret is an incomplete or invalid argon2 hash
    '''

    if not PASSWORD_CONTEXT.identify(secret):
        return PASSWORD_CONTEXT.hash(secret)

    try:
        argon2.from_string(secret)
    except (TypeError, ValueError):
        # Do not include the hash in the error or its traceback
        raise ValueError(
            'The password of the account is not a valid argon2 hash'
        ) from None

    return secret


def verify_password(password: str, password_hash: str) -> bool:
    '''
    Checks a password that was provided by a client. The hash itself is never
    accepted as password.
    '''

    return PASSWORD_CONTEXT.verify(password, password_hash)
