# Bouncy Castle vectors for X.509 alternative signatures

Independent test vectors for the hybrid certificates in
`docs/superpowers/specs/2026-12-18-post-quantum-hybrid-crypto-design.md`:
certificates and a CSR with an ECDSA P-256 signature and an ML-DSA-65
alternative signature (extensions and attributes 2.5.29.72
`subjectAltPublicKeyInfo`, 2.5.29.73 `altSignatureAlgorithm`, 2.5.29.74
`altSignatureValue`), made with Bouncy Castle 1.87.

```sh
docker build -t byoda-pq-vectors tools/pq-vectors
# write the vectors (bc-*.pem) to a directory
docker run --rm --user $(id -u):$(id -g) \
    -v $PWD/tests/collateral/pq:/out byoda-pq-vectors generate /out
# verify every certificate and CSR (*-csr.pem) in a directory; exit 0 if all
# ECDSA and ML-DSA signatures verify
docker run --rm -v $PWD/tests/collateral/pq:/out:ro byoda-pq-vectors verify /out
```

`verify` finds each certificate's issuer by subject name among the
certificates in the directory, so put a chain in its own directory.
`bc-mldsa-keys.pem` holds the ML-DSA private keys of the root, the
intermediate and the leaf, in that order; they are test material only.

## Findings (Bouncy Castle 1.87 source and output)

Certificates (`X509v3CertificateBuilder.build(signer, isCritical,
altSigner)`, `V3TBSCertificateGenerator.generatePreTBSCertificate`,
`X509CertificateHolder.isAlternativeSignatureValid`):

- The alternative signature covers `PreTbsCertificate`: the
  `TBSCertificate` fields in order **without the `signature`
  AlgorithmIdentifier**, and with the extensions minus `altSignatureValue`.
- Extension order: the caller's extensions in the order added (BYODA adds
  `subjectAltPublicKeyInfo` among them), then `altSignatureAlgorithm`, and
  `altSignatureValue` last. The other extensions keep their order in
  `PreTbsCertificate`.
- The ML-DSA signature uses an empty ML-DSA context.

CSRs (`PKCS10CertificationRequestBuilder.build(signer, altPublicKey,
altSigner)`, `PKCS10CertificationRequest.isAltSignatureValid`):

- The three fields are separate CSR **attributes**, not entries in the
  `extensionRequest` attribute. Each attribute's value is a SET of one:
  the `SubjectPublicKeyInfo`, the `AlgorithmIdentifier`, the BIT STRING.
- The alternative signature covers the DER `CertificationRequestInfo`
  with the `altSignatureValue` attribute removed. The attributes are a DER
  `SET`, so they are in sorted encoding order (in the vectors: .73, .72,
  .74); re-encoding with `pyasn1` reproduces the same bytes.
- The ML-DSA signature uses an empty ML-DSA context.

`xcheck.py` rebuilds both encodings with `pyasn1-modules` and verifies the
Bouncy Castle signatures with `cryptography`:

```sh
uv run python tools/pq-vectors/xcheck.py
```
