#!/usr/bin/env python3

'''
Test cases for hybrid ECDSA and ML-DSA signatures

:maintainer : Steven Hessing <steven@byoda.org>
:copyright  : Copyright 2026
:license    : GPLv3
'''

import unittest

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.mldsa import \
    MLDSA65PrivateKey
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

from byoda.secrets.hybrid_signature import HybridSignature
from byoda.secrets.hybrid_signature import SignaturePurpose
from byoda.secrets.hybrid_signature import hybrid_sign
from byoda.secrets.hybrid_signature import hybrid_verify
from byoda.secrets.hybrid_signature import signed_bytes


class TestHybridSignature(unittest.TestCase):
    def setUp(self) -> None:
        self.ec: ec.EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1())
        self.ml: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()

    def _sign_bytes(
        self, purpose: SignaturePurpose, message: bytes,
        format_version: int
    ) -> HybridSignature:
        data: bytes = signed_bytes(
            purpose, message, format_version=format_version
        )
        digest: hashes.Hash = hashes.Hash(hashes.SHA256())
        digest.update(data)
        ecdsa: bytes = self.ec.sign(
            digest.finalize(), ec.ECDSA(Prehashed(hashes.SHA256()))
        )
        mldsa: bytes = self.ml.sign(
            data, context=purpose.value.encode('ascii')
        )
        return HybridSignature(ecdsa=ecdsa, mldsa=mldsa)

    def _verify(self, signature: HybridSignature,
                purpose: SignaturePurpose, message: bytes) -> None:
        hybrid_verify(
            self.ec.public_key(), self.ml.public_key(), signature,
            purpose, message
        )

    def test_from_b64_round_trip(self) -> None:
        sig: HybridSignature = hybrid_sign(
            self.ec, self.ml, SignaturePurpose.CLAIM, b'msg')
        self.assertEqual(
            HybridSignature.from_b64(sig.ecdsa_b64(), sig.mldsa_b64()), sig
        )

    def test_from_b64_rejects_non_strict_base64(self) -> None:
        sig: HybridSignature = hybrid_sign(
            self.ec, self.ml, SignaturePurpose.CLAIM, b'msg')
        good: str = sig.mldsa_b64()
        bad_values: dict[str, object] = {
            'non-alphabet': good[:10] + '$' + good[11:],
            'embedded newline': good[:64] + '\n' + good[64:],
            'missing padding': 'YWJjZA',
            'non-zero padding bits': 'YWJjZB==',
            'urlsafe alphabet': good.replace('+', '-').replace('/', '_')
            if ('+' in good or '/' in good) else good[:10] + '-' + good[11:],
            'empty': '',
            'not a string': None,
        }
        for name, value in bad_values.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    HybridSignature.from_b64(sig.ecdsa_b64(), value)
                with self.assertRaises(ValueError):
                    HybridSignature.from_b64(value, sig.mldsa_b64())

    def test_signed_bytes_layout(self) -> None:
        data: bytes = signed_bytes(SignaturePurpose.CLAIM, b'msg')
        self.assertEqual(
            data, b'BYODA-SIG\x00' + bytes([5]) + b'claim'
            + (3).to_bytes(2, 'big') + b'msg')

    def test_round_trip(self) -> None:
        sig: HybridSignature = hybrid_sign(
            self.ec, self.ml, SignaturePurpose.CLAIM, b'msg')
        self.assertEqual(len(sig.mldsa), 3309)
        hybrid_verify(self.ec.public_key(), self.ml.public_key(), sig,
                      SignaturePurpose.CLAIM, b'msg')

    def test_tampered_ecdsa_rejected(self) -> None:
        sig: HybridSignature = hybrid_sign(
            self.ec, self.ml, SignaturePurpose.CLAIM, b'msg')
        ecdsa: bytearray = bytearray(sig.ecdsa)
        ecdsa[-1] ^= 0x01
        tampered: HybridSignature = HybridSignature(
            ecdsa=bytes(ecdsa), mldsa=sig.mldsa
        )
        with self.assertRaises(InvalidSignature):
            self._verify(tampered, SignaturePurpose.CLAIM, b'msg')

    def test_tampered_mldsa_rejected(self) -> None:
        sig: HybridSignature = hybrid_sign(
            self.ec, self.ml, SignaturePurpose.CLAIM, b'msg')
        mldsa: bytearray = bytearray(sig.mldsa)
        mldsa[-1] ^= 0x01
        tampered: HybridSignature = HybridSignature(
            ecdsa=sig.ecdsa, mldsa=bytes(mldsa)
        )
        with self.assertRaises(InvalidSignature):
            self._verify(tampered, SignaturePurpose.CLAIM, b'msg')

    def test_empty_mldsa_rejected(self) -> None:
        sig: HybridSignature = hybrid_sign(
            self.ec, self.ml, SignaturePurpose.CLAIM, b'msg')
        tampered: HybridSignature = HybridSignature(
            ecdsa=sig.ecdsa, mldsa=b''
        )
        with self.assertRaises(InvalidSignature):
            self._verify(tampered, SignaturePurpose.CLAIM, b'msg')

    def test_other_purpose_rejected(self) -> None:
        sig: HybridSignature = hybrid_sign(
            self.ec, self.ml, SignaturePurpose.CLAIM, b'msg')
        with self.assertRaises(InvalidSignature):
            self._verify(sig, SignaturePurpose.DATA_CONTRACT, b'msg')

    def test_other_version_rejected(self) -> None:
        sig: HybridSignature = self._sign_bytes(
            SignaturePurpose.CLAIM, b'msg', format_version=2
        )
        with self.assertRaises(InvalidSignature):
            self._verify(sig, SignaturePurpose.CLAIM, b'msg')


if __name__ == '__main__':
    unittest.main()
