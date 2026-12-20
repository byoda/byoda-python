# Hybrid Post-Quantum Cryptography Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every BYODA signature, certificate chain, at-rest encryption
and TLS key exchange hybrid (classical plus post-quantum), so protection
holds if either algorithm is broken, before the new byoda.net network is
created.

**Architecture:** ECDSA P-256 certificates carry an ML-DSA-65 key and the
issuer's ML-DSA-65 signature in the X.509 alternative-key extensions. One
`CertValidator` enforces both paths up to a pinned root for every
certificate that enters a process. Data signatures are two signatures over
domain-separated bytes. At-rest encryption is AES-256-GCM with per-file
keys, and the data key is wrapped with ECDH P-256 and ML-KEM-768 combined
in HKDF. Angie moves to an OpenSSL with X25519MLKEM768.

**Tech Stack:** Python 3.14, `cryptography` 49 (ML-DSA, ML-KEM, X.509),
`pyasn1` and `pyasn1-modules` (PreTbsCertificate DER), orjson, unittest,
Angie on Ubuntu 26.10 with OpenSSL 3.5+, Bouncy Castle (Java) for
independent test vectors only.

**Spec:** `docs/superpowers/specs/2026-12-18-post-quantum-hybrid-crypto-design.md`

## Global Constraints

- Algorithms: ECDSA P-256 with SHA-256; ML-DSA-65; ECDH P-256; ML-KEM-768;
  AES-256-GCM; HKDF-SHA256; TLS group X25519MLKEM768.
- Fail closed: any missing post-quantum part or failed check raises; no
  classical-only fallback anywhere.
- Never infer a validation profile from the extensions a certificate has.
- Signature format version 3 everywhere; versions none, 1 and 2 rejected.
- Hybrid certificates: root CA, every intermediate CA, every data
  certificate. TLS leaf certificates are classical.
- At most 3 intermediate CAs between root and leaf.
- Root pin: SHA-384 of the DER root certificate.
- File chunk plaintext size 65,536 bytes; reject chunk lengths above
  65,536 + 16.
- Tests use `unittest`, never pytest. Unit tests in `tests/unit`,
  integration tests in `tests/integration`.
- Run tests with `uv run python -m unittest <module>`; add dependencies
  with `uv add`.
- Lines at most 80 characters; f-strings; type annotations on variables.
- `Secret` uses `__slots__`: every new attribute must be added to it.
- Hostnames in code and tests: only `localhost` and the allowed
  scrape.exchange names; byoda test networks use names already in the
  test suite. No IP addresses other than loopback.

## Review Focus

1. A key file written before this change (EC key only) is loaded after it:
   expect a clear error naming the secret and the missing key, not a
   traceback or a silent classical-only secret. Test in Task 4.
2. A backup or document encrypted with Fernet before this change is
   decrypted after it, either a single Fernet token or a file in today's
   `encrypt_file` format (`u32le` length, then a Fernet token, repeated):
   expect a clear "unsupported format" error and no partial output. Test
   in Task 13.
3. A downloaded chain arrives in another order, includes the root,
   includes an unrelated extra certificate, or includes two candidate
   issuers with the same subject name: expect it to validate when a
   correct path exists, choosing the issuer by AKI and signature, with
   extras ignored. Test in Task 6.
4. A process starts for a network that has no compiled-in pin and no
   config override: expect startup to fail with an error naming the
   network, before any request is served. Test in Task 7.
5. The validated-certificate cache under the scale budget: each entry
   holds a leaf of about 6 KB and a path of up to three intermediates.
   Intermediates are stored once and shared between entries, so retained
   memory at the default 10,000 entries stays under 100 MB, measured with
   representative member-data paths. Test in Task 8.

---

## File Structure

New files, all in `byoda/secrets/`:

| File | Responsibility |
|---|---|
| `hybrid_signature.py` | `SignaturePurpose`, `HybridSignature`, signed-bytes format, hybrid sign and verify |
| `altsig.py` | Alternative-key extensions, `PreTbsCertificate`, hybrid certificate and CSR building and alt-signature verification |
| `key_bundle.py` | One key file holding EC, ML-DSA and ML-KEM private keys |
| `cert_validator.py` | `CertProfile`, `ExpectedIdentity`, `CertValidator` with path, profile, identity and issuer checks |
| `validated_cert_cache.py` | Bounded cache of validated certificates keyed by identity |
| `encryption.py` | AES-256-GCM message and file formats, hybrid key wrapping |

Also new: `tools/pq-vectors/` (a Java program and Dockerfile for Bouncy
Castle vectors), `tests/collateral/pq/` (vectors), and one test module per
new file under `tests/unit/`.

Modified: `byoda/secrets/secret.py`, `ca_secret.py`, `data_secret.py`,
`networkrootca_secret.py`, the per-entity secret classes, `byoda/config.py`,
`byoda/util/message_signature.py`, `byoda/datamodel/schema.py`,
`claim.py`, `data_proxy.py`, `memberdata.py`, `network.py`, `service.py`,
`member.py`, `account.py`, `byoda/models/data_api_models.py`,
`byoda/models/content_key.py`, `byoda/requestauth/requestauth.py`,
`byoda/storage/sqlite.py`, `byoda/storage/postgres.py`,
`byoda/datastore/document_store.py`, `svcserver/routers/member.py`,
`svcserver/routers/app.py`, `dirserver/routers/account.py`,
`dirserver/routers/service.py`, tools under `tools/`, the Angie configs and
`Dockerfile-angie`, and the collateral schemas.

---

### Task 1: Settle the PreTbsCertificate encoding and produce Bouncy Castle vectors

The two design reviews disagree on whether the `signature`
AlgorithmIdentifier is omitted from `PreTbsCertificate`. This task decides
it from the standard and Bouncy Castle before any certificate code exists.

**Files:**
- Create: `tools/pq-vectors/Dockerfile`, `tools/pq-vectors/Vectors.java`,
  `tools/pq-vectors/README.md`
- Create: `tests/collateral/pq/bc-root.pem`, `bc-intermediate.pem`,
  `bc-leaf.pem`, `bc-leaf-csr.pem`, `bc-mldsa-keys.pem`
- Modify: `docs/superpowers/specs/2026-12-18-post-quantum-hybrid-crypto-design.md`
  (Hybrid certificates section, only if the finding differs)

**Interfaces:**
- Produces: vector files in `tests/collateral/pq/`; `Vectors.java verify
  <dir>` mode, used by Task 3 to check BYODA-produced certificates.

- [ ] **Step 1: Check the standard.** Read ITU-T X.509 (10/2019), the
  definition of `PreTbsCertificate` and of the `altSignatureValue`
  extension, and Bouncy Castle's `TBSCertificate`/`generatePreTBSCertificate`
  source. Record in `tools/pq-vectors/README.md`: whether `signature` is
  omitted, the extension order Bouncy Castle uses, and for CSRs: where
  the three alternative-key fields go (Bouncy Castle's
  `PKCS10CertificationRequestBuilder` writes them as three separate
  attributes, not inside `extensionRequest`), their order, and what the
  alternative signature covers.
- [ ] **Step 2: Correct the spec if needed.** If either finding (the
  certificate or the CSR encoding) differs from the spec's Hybrid
  certificates or CSRs sections, update them, and commit the spec change
  separately.
- [ ] **Step 3: Write `Vectors.java`.** Mode `generate <dir>`: create an
  ECDSA P-256 + ML-DSA-65 root, an intermediate CA and a data leaf with
  alternative signatures, and a CSR with an alternative signature, using
  Bouncy Castle's builders with an alternative `ContentSigner`. Use fixed
  subject names `CN=root-ca.test.net`, `CN=accounts-ca.test.net`,
  `CN=leaf.test.net`. Mode `verify <dir>`: verify ECDSA and alternative
  signatures of every `*.pem` chain in `<dir>`, exit 0 only if all verify.
- [ ] **Step 4: Write the Dockerfile.** `FROM eclipse-temurin:21-jdk`,
  download pinned `bcprov-jdk18on` and `bcpkix-jdk18on` jars (a version
  with ML-DSA and alternative-signature support), compile `Vectors.java`.
- [ ] **Step 5: Generate the vectors.**
  Run: `docker build -t byoda-pq-vectors tools/pq-vectors && docker run --rm -v $PWD/tests/collateral/pq:/out byoda-pq-vectors generate /out`
  Expected: the five files exist; `openssl x509 -in tests/collateral/pq/bc-leaf.pem -noout -text` shows extensions 2.5.29.72, .73 and .74.
- [ ] **Step 6: Commit**

```bash
git add tools/pq-vectors tests/collateral/pq
git commit -m "Add Bouncy Castle vectors for alternative-signature certificates"
```

---

### Task 2: Hybrid signature primitives

**Files:**
- Create: `byoda/secrets/hybrid_signature.py`
- Test: `tests/unit/hybrid_signature_test.py`

**Interfaces:**
- Produces:
  - `class SignaturePurpose(StrEnum)`: `DATA_CONTRACT = 'data-contract'`,
    `CLAIM = 'claim'`, `DATA_PROXY_REQUEST = 'data-proxy-request'`
  - `HYBRID_FORMAT_VERSION: int = 3`
  - `@dataclass(frozen=True) class HybridSignature`: `ecdsa: bytes`,
    `mldsa: bytes`; `ecdsa_b64() -> str`; `mldsa_b64() -> str`;
    `@staticmethod from_b64(ecdsa: str, mldsa: str) -> HybridSignature`
  - `signed_bytes(purpose: SignaturePurpose, message: bytes,
    format_version: int = 3) -> bytes`
  - `hybrid_sign(ec_key: EllipticCurvePrivateKey, mldsa_key:
    MLDSA65PrivateKey, purpose: SignaturePurpose, message: bytes) ->
    HybridSignature`
  - `hybrid_verify(ec_pub: EllipticCurvePublicKey, mldsa_pub:
    MLDSA65PublicKey, signature: HybridSignature, purpose:
    SignaturePurpose, message: bytes) -> None`, raises
    `cryptography.exceptions.InvalidSignature`

- [ ] **Step 1: Write the failing tests**

```python
class TestHybridSignature(unittest.TestCase):
    def setUp(self) -> None:
        self.ec: ec.EllipticCurvePrivateKey = ec.generate_private_key(
            ec.SECP256R1())
        self.ml: MLDSA65PrivateKey = MLDSA65PrivateKey.generate()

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

    def test_tampered_ecdsa_rejected(self) -> None: ...
    def test_tampered_mldsa_rejected(self) -> None: ...
    def test_empty_mldsa_rejected(self) -> None: ...
    def test_other_purpose_rejected(self) -> None: ...
    def test_other_version_rejected(self) -> None: ...
```

Each `..._rejected` test asserts `InvalidSignature` from `hybrid_verify`.
Tampering flips the last byte of the named signature; "empty" uses
`b''`; "other purpose" verifies a `CLAIM` signature as
`DATA_CONTRACT`; "other version" builds the ECDSA and ML-DSA signatures
over `signed_bytes(..., format_version=2)` and verifies with the default.

- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.hybrid_signature_test -v`
Expected: FAIL, `ModuleNotFoundError: byoda.secrets.hybrid_signature`

- [ ] **Step 3: Implement `byoda/secrets/hybrid_signature.py`.** ECDSA
  signs `SHA-256(signed_bytes)` with `ec.ECDSA(Prehashed(SHA256()))`;
  ML-DSA signs `signed_bytes` with `context=purpose.value.encode()`.
  `hybrid_verify` verifies both and lets either `InvalidSignature` raise.
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.hybrid_signature_test -v`
Expected: PASS, 7 tests

- [ ] **Step 5: Commit**

```bash
git add byoda/secrets/hybrid_signature.py tests/unit/hybrid_signature_test.py
git commit -m "Add hybrid ECDSA and ML-DSA signature primitives"
```

---

### Task 3: Alternative-key extensions and PreTbsCertificate

**Files:**
- Create: `byoda/secrets/altsig.py`
- Modify: `pyproject.toml`, `uv.lock` (`uv add pyasn1 pyasn1-modules`)
- Test: `tests/unit/altsig_test.py`

**Interfaces:**
- Consumes: Task 1 vectors and `Vectors.java verify`.
- Produces:
  - OIDs: `OID_SUBJECT_ALT_PUBLIC_KEY_INFO = '2.5.29.72'`,
    `OID_ALT_SIGNATURE_ALGORITHM = '2.5.29.73'`,
    `OID_ALT_SIGNATURE_VALUE = '2.5.29.74'`, `OID_ML_DSA_65 =
    '2.16.840.1.101.3.4.3.18'`
  - `class AltSignatureError(ValueError)`
  - `sign_hybrid_certificate(builder: x509.CertificateBuilder,
    subject_mldsa_pub: MLDSA65PublicKey, issuer_ec_key:
    EllipticCurvePrivateKey, issuer_mldsa_key: MLDSA65PrivateKey) ->
    x509.Certificate`
  - `pre_tbs_certificate(cert: x509.Certificate) -> bytes`
  - `alt_public_key(cert: x509.Certificate) -> MLDSA65PublicKey`, raises
    `AltSignatureError` if any of the three extensions is missing, is
    duplicated, or names another algorithm
  - `verify_alt_signature(cert: x509.Certificate, issuer_mldsa_pub:
    MLDSA65PublicKey) -> None`, raises `AltSignatureError`
  - `sign_hybrid_csr(builder: x509.CertificateSigningRequestBuilder,
    ec_key: EllipticCurvePrivateKey, mldsa_key: MLDSA65PrivateKey) ->
    x509.CertificateSigningRequest`
  - `verify_csr_alt_signature(csr: x509.CertificateSigningRequest) ->
    MLDSA65PublicKey`, raises `AltSignatureError`
  - `has_alt_extensions(cert_or_csr) -> bool` (for rejecting extensions
    on TLS CSRs only; never for choosing a profile)

- [ ] **Step 1: Write the failing tests** in `tests/unit/altsig_test.py`:
  - `test_bc_vectors_verify`: load `tests/collateral/pq/bc-*.pem`;
    `verify_alt_signature(leaf, alt_public_key(intermediate))`,
    `verify_alt_signature(intermediate, alt_public_key(root))` and
    `verify_csr_alt_signature(csr)` do not raise.
  - `test_round_trip`: a self-signed root and a leaf signed with
    `sign_hybrid_certificate` verify with `verify_alt_signature`, and the
    leaf's ECDSA signature verifies with
    `leaf.verify_directly_issued_by(root)`.
  - `test_extension_order`: the leaf's extension OIDs end with `.72`,
    `.73`, `.74` in that order.
  - `test_tampered_alt_signature`, `test_missing_extension` (three
    variants via `subTest`, each rebuilt without one extension),
    `test_copied_alt_signature` (an `altSignatureValue` copied from
    another certificate), `test_wrong_parameter_set` (an ML-DSA-44 key in
    `.72`): each asserts `AltSignatureError`.
  - `test_csr_round_trip` and `test_csr_bad_alt_signature`.
  - `test_pre_tbs_is_deterministic`: `pre_tbs_certificate(cert)` called
    twice returns equal bytes, and differs from `cert.tbs_certificate_bytes`.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.altsig_test -v`
Expected: FAIL, `ModuleNotFoundError: byoda.secrets.altsig`

- [ ] **Step 3: Add dependencies.** Run `uv add pyasn1 pyasn1-modules`.
- [ ] **Step 4: Implement `byoda/secrets/altsig.py`.** Extension values are
  DER, wrapped in `x509.UnrecognizedExtension`, all non-critical, added in
  the order `.72`, `.73`, then `.74` last. `sign_hybrid_certificate`
  algorithm, because `cryptography` can't sign a TBS it hasn't built:

```text
1. builder += .72 (subject ML-DSA SPKI) and .73 (ML-DSA-65 AlgorithmIdentifier)
2. tmp = builder.sign(issuer_ec_key, SHA256())          # throwaway
3. pre = pre_tbs_certificate(tmp)                        # .74 absent
4. alt = issuer_mldsa_key.sign(pre)
5. return (builder + .74 BIT STRING(alt)).sign(issuer_ec_key, SHA256())
```

  `pre_tbs_certificate` decodes `cert.tbs_certificate_bytes` with
  `pyasn1_modules.rfc5280.TBSCertificate`, drops the `.74` extension and
  (per Task 1's finding) the `signature` field, and DER-encodes the
  remaining fields as a SEQUENCE. Serial, validity and names in step 5 are
  identical to step 2, because the same builder is used. The CSR functions
  follow the same pattern over `CertificationRequestInfo`, with the three
  fields as separate CSR attributes, as Task 1 recorded (not in the
  `extensionRequest` attribute). `cryptography`'s CSR builder can't add
  arbitrary attributes with these OIDs, so build the
  `CertificationRequestInfo` with `pyasn1-modules` `rfc2986` and sign it
  directly with both keys.
- [ ] **Step 5: Run to see them pass**

Run: `uv run python -m unittest tests.unit.altsig_test -v`
Expected: PASS

- [ ] **Step 6: Check against Bouncy Castle.** Write the round-trip root,
  leaf and CSR from `test_round_trip` to a temporary directory and run
  `docker run --rm -v <dir>:/in byoda-pq-vectors verify /in`.
  Expected: exit status 0. Add this as
  `tests/integration/altsig_bc_interop_test.py`, skipped when Docker is
  unavailable.
- [ ] **Step 7: Commit**

```bash
git add byoda/secrets/altsig.py tests/unit/altsig_test.py \
  tests/integration/altsig_bc_interop_test.py pyproject.toml uv.lock
git commit -m "Add X.509 alternative-signature certificates and CSRs"
```

---

### Task 4: Private key bundles and hybrid secrets

**Files:**
- Create: `byoda/secrets/key_bundle.py`
- Modify: `byoda/secrets/secret.py` (`__slots__`, `__init__`,
  `generate_private_key`, `load`, `load_private_key`, `save`,
  `save_private_key`, `private_key_as_bytes`, `save_tmp_private_key`)
- Modify: CA and data secret classes, to set the class flags
- Test: `tests/unit/key_bundle_test.py`

**Interfaces:**
- Produces:
  - `class KeyBundleError(ValueError)`
  - `@dataclass class KeyBundle`: `ec: EllipticCurvePrivateKey`,
    `mldsa: MLDSA65PrivateKey | None`, `mlkem: MLKEM768PrivateKey | None`;
    `to_pem(password: str) -> bytes` (consecutive encrypted PKCS8 PEM
    blocks in the order EC, ML-DSA, ML-KEM);
    `@staticmethod from_pem(data: bytes, password: str, expect_mldsa:
    bool, expect_mlkem: bool, name: str) -> KeyBundle`, raises
    `KeyBundleError` whose message contains `name` and the missing or
    extra key type
  - `Secret` class variables `HYBRID: ClassVar[bool] = False` and
    `KEM: ClassVar[bool] = False`. `HYBRID = True` on `CaSecret` and
    `DataSecret` and their subclasses; `KEM = True` on `DataSecret`.
  - `Secret` attributes (add to `__slots__`): `mldsa_private_key:
    MLDSA65PrivateKey | None`, `mlkem_private_key: MLKEM768PrivateKey |
    None`, `validated: bool` (only `Secret.validate`, Task 6, sets it to
    true)
  - `Secret.mldsa_public_key() -> MLDSA65PublicKey`, from the private key
    if loaded, else `altsig.alt_public_key(self.cert)`

- [ ] **Step 1: Write the failing tests:**
  - `test_round_trip_all_keys`, `test_round_trip_ec_only` (a TLS secret).
  - `test_missing_mldsa_names_secret`: an EC-only PEM loaded with
    `expect_mldsa=True, name='member-data'` raises `KeyBundleError` whose
    message contains `'member-data'` and `'ML-DSA'` (Review Focus 1).
  - `test_extra_key_rejected`: an ML-KEM block where none is expected.
  - `test_wrong_password_rejected`.
  - `test_secret_save_load_matches`: a `DataSecret` saved with a
    temporary local storage driver and loaded back has all three keys;
    with the ML-DSA key swapped for another key, `load` raises
    `KeyBundleError` for the mismatch with `subjectAltPublicKeyInfo`.
  - `test_cert_only_load_needs_no_key_file`.
  - `test_matching_keys_do_not_validate`: a `DataSecret` loaded with
    matching private keys has `validated == False`, for a current
    certificate, an expired certificate and a certificate issued under an
    unrelated root.
  - `test_tmp_private_key_is_ec_only`: the file from
    `save_tmp_private_key` contains exactly one PEM block and loads as an
    EC key.
  - `test_root_ca_save_keeps_mldsa`: `NetworkRootCaSecret.save` then
    `load(with_private_key=True)` keeps the ML-DSA key.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.key_bundle_test -v`
Expected: FAIL, `ModuleNotFoundError: byoda.secrets.key_bundle`

- [ ] **Step 3: Implement `key_bundle.py`, then wire it into `Secret`.**
  `generate_private_key` also generates the ML-DSA key when `HYBRID` and
  the ML-KEM key when `KEM`. `save_private_key` writes
  `KeyBundle.to_pem` in one storage write (local: temporary file and
  `os.replace`; cloud drivers: one object write). `save` writes the key
  file before the certificate. `load(with_private_key=True)` checks each
  key against the certificate (key consistency only) and leaves
  `validated` false: matching keys show possession, not that the
  certificate is current, correctly issued or under the pinned root.
  Trust comes only from `Secret.validate`; Task 9 validates own secrets
  where they are loaded. `NetworkRootCaSecret.save` calls
  the same bundle writer.
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.key_bundle_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda/secrets/key_bundle.py byoda/secrets/*.py tests/unit/key_bundle_test.py
git commit -m "Store hybrid private keys in one key bundle per secret"
```

---

### Task 5: Hybrid issuance: self-signed root, CSRs, sign_csr

**Files:**
- Modify: `byoda/secrets/secret.py` (`create_selfsigned_cert`,
  `create_csr`), `byoda/secrets/ca_secret.py` (`review_csr_crypto`,
  `review_csr`, `sign_csr`), CA subclasses
- Test: `tests/unit/hybrid_issuance_test.py`; update
  `tests/unit/cert_lifetimes_test.py` and `tests/unit/secret_test.py`
  where they call `review_csr_crypto`

**Interfaces:**
- Consumes: Task 3 `sign_hybrid_certificate`, `sign_hybrid_csr`,
  `verify_csr_alt_signature`, `has_alt_extensions`; Task 4 keys.
- Produces:
  - `CaSecret.profile_for_csr(self, csr: CSR) -> CertProfile`: from the
    entity type of the CSR's common name, as parsed by
    `review_commonname`. CA entity types map to `INTERMEDIATE_CA`, data
    types (`*_DATA`) to `DATA_LEAF`, others to `TLS_LEAF`.
    (`CertProfile` is defined in Task 6; this task imports it.)
  - `CaSecret.review_csr_crypto(self, csr: CSR, profile: CertProfile) ->
    None` (instance method, was static)
  - `sign_csr` unchanged signature; always calls `review_csr` and
    `review_csr_crypto(csr, self.profile_for_csr(csr))`, including when
    `expire` is given.

Order note: create `cert_validator.py` with only the `CertProfile` enum
in this task; Task 6 adds the rest of the module.

- [ ] **Step 1: Write the failing tests:**
  - `test_root_is_hybrid`: a new `NetworkRootCaSecret` has all three
    extensions; its ML-DSA self-signature verifies with its own
    `alt_public_key`.
  - `test_ca_chain_hybrid`: root → network services CA → service CA →
    members CA → member data; each certificate's alt signature verifies
    with its issuer's ML-DSA key.
  - `test_tls_leaf_is_classical`: a member TLS certificate has no alt
    extensions.
  - `test_data_leaf_has_no_tls_eku`: a member data certificate has no
    serverAuth or clientAuth extended key usage, so it fails the TLS leaf
    profile.
  - `test_pathlen`: services CA has `pathLenConstraint` 2, service CA 1,
    members CA 0.
  - `test_ski_aki`: every issued certificate's authority key identifier
    equals its issuer's subject key identifier.
  - `test_data_csr_without_alt_rejected`,
    `test_data_csr_bad_alt_signature_rejected`,
    `test_tls_csr_with_alt_rejected`: each `sign_csr` raises `ValueError`.
  - `test_sign_csr_with_expire_still_reviews`: a TLS CSR with alt
    extensions passed with `expire=30` raises `ValueError`.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.hybrid_issuance_test -v`
Expected: FAIL

- [ ] **Step 3: Implement.** `create_selfsigned_cert` and `create_csr` use
  the Task 3 functions when `HYBRID`. `sign_csr` uses
  `sign_hybrid_certificate` for CA and data profiles and plain ECDSA for
  TLS; sets `BasicConstraints(ca=True, path_length=self.max_path_length -
  1)` for CA certificates; adds `SubjectKeyIdentifier` and
  `AuthorityKeyIdentifier`. Subclasses set `max_path_length` from the root's
  `_PATHLEN = 3` downward.
- [ ] **Step 4: Run to see them pass, plus the existing suites**

Run: `uv run python -m unittest tests.unit.hybrid_issuance_test tests.unit.cert_lifetimes_test tests.unit.secret_test -v`
Expected: PASS (`test_tls_negotiation` may still hang as on main; run it
with `timeout 240` and report it, it is not part of this task)

- [ ] **Step 5: Commit**

```bash
git add byoda/secrets tests/unit/hybrid_issuance_test.py tests/unit/cert_lifetimes_test.py tests/unit/secret_test.py
git commit -m "Issue hybrid CA and data certificates"
```

---

### Task 6: CertValidator

**Files:**
- Modify: `byoda/secrets/cert_validator.py` (complete it)
- Modify: `byoda/secrets/secret.py` (`validate`,
  `validate_python_cryptography`; remove the ignored `VerificationError`)
- Modify: per-entity secret classes lacking `create_common_name`
- Test: `tests/unit/cert_validator_test.py`

**Interfaces:**
- Produces:
  - `class CertProfile(Enum)`: `ROOT_CA`, `INTERMEDIATE_CA`, `DATA_LEAF`,
    `TLS_LEAF`
  - `class CertValidationError(ValueError)`
  - `@dataclass(frozen=True) class ExpectedIdentity`: `id_type: IdType`,
    `network: str`, `entity_id: UUID | int | None = None`,
    `service_id: int | None = None`
  - `EXPECTED_ISSUER: dict[IdType, IdType]`, from the spec's issuer
    table, for example `IdType.MEMBER_DATA: IdType.MEMBERS_CA`,
    `IdType.SERVICE_CA: IdType.SERVICES_CA`, `IdType.NETWORK_DATA: None`
    (root)
  - `expected_common_name(expected: ExpectedIdentity) -> str`, using each
    secret class's static `create_common_name`; add the helper with the
    same pattern to classes that lack one
  - `class CertValidator`: `__init__(self, root: x509.Certificate)`;
    `validate(self, cert: x509.Certificate, chain:
    list[x509.Certificate], profile: CertProfile, expected:
    ExpectedIdentity | None, now: datetime | None = None) -> datetime`,
    returning the earliest `not_after` on the path
  - `Secret.validate(self, profile: CertProfile, expected:
    ExpectedIdentity | None, root_ca: CaSecret) -> None`; sets
    `self.validated = True` on success. Task 7 makes `root_ca` optional,
    defaulting to the pinned root of the secret's network.

- [ ] **Step 1: Write the failing tests, and migrate the old callers.**
  Update the existing `validate(root_ca, with_openssl=...)` calls in
  `tests/unit/secret_test.py` (lines 394 and 1668 to 1774) to the new
  signature with the profile and expected identity of each secret, and
  drop the `with_openssl` argument (the new signature has none;
  `validate_with_openssl` stays as a separate, ECDSA-only check). Build fixtures with
  Task 5 for two services under one root. Each rejection asserts
  `CertValidationError`:
  - `test_valid_member_data_path` returns the earliest `not_after`.
  - `test_ecdsa_invalid_mldsa_valid`, `test_mldsa_invalid_ecdsa_valid`.
  - `test_issuer_name_mismatch`, `test_aki_mismatch`.
  - `test_duplicate_extension`, `test_unknown_critical_extension`.
  - `test_expired_intermediate` (`now` after the intermediate's
    `not_after`).
  - `test_pathlen_violated`, `test_too_many_intermediates` (4).
  - `test_tls_leaf_as_data_leaf`, `test_data_leaf_as_tls_leaf`,
    `test_data_leaf_without_extensions`.
  - `test_wrong_common_name`: member B's certificate validated as member
    A.
  - `test_other_service_members_ca`: a certificate with member A's
    expected common name, issued by service 2's members CA, expected
    under service 1.
  - `test_chain_order_and_extras` (Review Focus 3): the chain reversed,
    with the root included, and with an unrelated certificate appended,
    still validates.
  - `test_competing_issuers_same_subject` (Review Focus 3): the chain
    holds two intermediates with the same subject name, one with the
    right key and one with another key (and its own SKI). The path is
    built through the right one, in either order. With only the wrong
    one present, validation fails.
  - `test_root_profile`: a root whose ML-DSA self-signature is tampered.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.cert_validator_test -v`
Expected: FAIL

- [ ] **Step 3: Implement.** Build the path from the leaf by issuer name
  and AKI over `chain + [root]`, ignoring certificates not on the path.
  Apply the per-link checks in the spec's list, then the profile's leaf
  constraints, then the expected common name and `EXPECTED_ISSUER`.
  Rely on `cryptography`'s parser for duplicate-extension rejection, and
  assert that in the test. Do not use `PolicyBuilder` unless its extension
  policies accept BYODA's certificates without ignoring errors.
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.cert_validator_test -v`
and `timeout -k 5 240 uv run python -m unittest tests.unit.secret_test -v`
Expected: PASS, except the known `test_tls_negotiation` hang

- [ ] **Step 5: Commit**

```bash
git add byoda/secrets tests/unit/cert_validator_test.py tests/unit/secret_test.py
git commit -m "Validate hybrid certificate paths with profiles and identities"
```

---

### Task 7: Root CA pinning

**Files:**
- Modify: `byoda/secrets/networkrootca_secret.py`, `byoda/config.py`,
  `byoda/datamodel/network.py`, `tools/create_network.py`,
  `tools/create_service_secrets.py`
- Test: `tests/unit/root_pin_test.py`; update `tests/lib/setup.py` so test
  networks set the override

**Interfaces:**
- Produces:
  - `ROOT_CA_FINGERPRINTS: dict[str, str]` in `networkrootca_secret.py`,
    lower-case hex SHA-384. `byoda.net` gets the placeholder
    `'UNSET'`, which matches no fingerprint: loading the byoda.net root
    raises `RootCaPinError` saying the pin is unset, until the network
    reset after this plan sets the real value (see Task 16). A test
    asserts this.
  - `config.root_ca_fingerprint_overrides: dict[str, str] = {}`
  - `class RootCaPinError(ValueError)`
  - `NetworkRootCaSecret.__init__(..., new_root: bool = False)`
  - `NetworkRootCaSecret.pinned_fingerprint(network: str) -> str`, raises
    `RootCaPinError` naming the network when there is neither a pin nor an
    override
  - `NetworkRootCaSecret.check_pin(self) -> None`, called by `load`,
    `from_string` and `save` unless `new_root` is set and the certificate
    was created in this process
  - `tools/create_network.py --new-root`, which prints
    `root CA SHA-384 fingerprint: <hex>`
  - `Secret.validate(..., root_ca: CaSecret | None = None)`: when `None`,
    it loads the pinned root of the secret's network

- [ ] **Step 1: Write the failing tests:**
  - `test_matching_root_accepted`.
  - `test_other_root_rejected_on_load`, `..._on_from_string`,
    `..._on_save`: an independently created hybrid root raises
    `RootCaPinError`, and after `save` no file exists.
  - `test_download_path_rejects_and_does_not_save`: patch `ApiClient.call`
    in `Network` to return another root's PEM; `Network` raises
    `RootCaPinError` and nothing is saved.
  - `test_unknown_network_fails_at_startup` (Review Focus 4): a network
    with no pin and no override raises `RootCaPinError` whose message
    contains the network name.
  - `test_create_network_requires_new_root_flag`: running the tool without
    `--new-root` against an empty directory exits non-zero.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.root_pin_test -v`
Expected: FAIL

- [ ] **Step 3: Implement**, then set the override for the test network
  in `tests/lib/setup.py` from the root it creates.
- [ ] **Step 4: Run to see them pass, plus the suites that create
  networks**

Run: `uv run python -m unittest tests.unit.root_pin_test tests.unit.secret_test tests.unit.cert_lifetimes_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda tools tests
git commit -m "Pin the network root CA by SHA-384 fingerprint"
```

---

### Task 8: Validated-certificate cache and unvalidated secrets

**Files:**
- Create: `byoda/secrets/validated_cert_cache.py`
- Modify: `byoda/config.py` (replace `data_certs`),
  `byoda/secrets/secret.py` (`from_string`, certificate-only `load`)
- Test: `tests/unit/validated_cert_cache_test.py`

**Interfaces:**
- Produces:
  - `class ValidatedCertCache`: `__init__(self, max_entries: int =
    10_000)`; `get(self, fingerprint: bytes, profile: CertProfile,
    expected: ExpectedIdentity, now: datetime | None = None) ->
    tuple[x509.Certificate, list[x509.Certificate]] | None`; `put(self,
    fingerprint: bytes, profile: CertProfile, expected:
    ExpectedIdentity, cert: x509.Certificate, chain:
    list[x509.Certificate], not_after: datetime) -> None`; LRU eviction
  - `config.validated_certs: ValidatedCertCache`
  - `class UnvalidatedSecretError(ValueError)`. `from_string` and
    `load(with_private_key=False)` leave `validated = False`.

- [ ] **Step 1: Write the failing tests:**
  - `test_hit_same_identity`, `test_miss_other_identity` (same
    fingerprint, other member).
  - `test_expired_entry_removed`: with `now` after `not_after`, `get`
    returns `None` and the entry is gone.
  - `test_lru_eviction` with `max_entries=2`.
  - `test_intermediates_shared`: two entries whose paths share an
    intermediate hold the same `x509.Certificate` object for it.
  - `test_default_bound_memory` (Review Focus 5): `max_entries` defaults
    to 10,000. Fill a cache with 10,000 distinct member-data leaves under
    one service (leaf plus service members CA and service CA, as built by
    Task 5) and assert, with `tracemalloc`, that retained memory is under
    100 MB.
  - `test_from_string_is_unvalidated`.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.validated_cert_cache_test -v`
Expected: FAIL

- [ ] **Step 3: Implement**, with an `OrderedDict` keyed by `(fingerprint,
  profile, expected)` whose values hold the leaf, the intermediates'
  fingerprints and `not_after`, and a second dictionary of intermediates
  keyed by fingerprint. Remove an intermediate when no entry refers to
  it.
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.validated_cert_cache_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda/secrets/validated_cert_cache.py byoda/config.py byoda/secrets/secret.py tests/unit/validated_cert_cache_test.py
git commit -m "Cache validated certificates by identity"
```

---

### Task 9: Validate every certificate entry point

**Files:**
- Modify: every certificate-only `load(with_private_key=False)` call
  site: `byoda/datamodel/service.py` (lines 287, 290, 602, 638, 734),
  `byoda/datamodel/member.py` (lines 281, 284, 780),
  `byoda/datamodel/network.py` (lines 327, 351),
  `byoda/requestauth/requestauth.py` (line 851),
  `byoda/servers/service_server.py` (line 237),
  `byoda/servers/app_server.py` (line 151); the places that load a
  process's own secrets with private keys
- Modify: `byoda/secrets/secret.py` (`download`),
  `byoda/secrets/data_secret.py` (`download`),
  `byoda/secrets/member_data_secret.py` (`download`),
  `byoda/secrets/app_data_secret.py` (cache, around lines 155 to 190),
  `byoda/datamodel/network.py` (`load_network_secrets`),
  `byoda/datamodel/service.py` (`get_csr_signature`,
  `download_data_secret`), `byoda/datamodel/member.py`
  (`update_registration`, `download_secret`),
  `byoda/datamodel/account.py` (`_create_secret`),
  `byoda/requestauth/requestauth.py` (`_verify_pod_client_certchain`),
  `dirserver/routers/service.py` (PUT, around line 342; chain return,
  line 292), `dirserver/routers/account.py` (line 160),
  `svcserver/routers/member.py` (PUT, around line 218; chain return,
  line 162)
- Test: `tests/unit/cert_entry_points_test.py`,
  `tests/integration/restart_reload_test.py`

**Interfaces:**
- Consumes: `Secret.validate`, `ExpectedIdentity`, `CertProfile`,
  `config.validated_certs`.
- Produces: every `download` gains a required `expected:
  ExpectedIdentity` parameter. Chain-returning endpoints return leaf plus
  intermediates, without the root, in the existing response fields.

- [ ] **Step 1: Write the failing tests.** For each entry point, a
  `subTest` that feeds a valid hybrid data certificate of another member
  (or service, or app) and asserts `CertValidationError`, then asserts the
  cache is empty. Patch the HTTP layer (`ApiClient.call`,
  `Secret.download`'s client) to return the fixture. Also:
  - `test_put_member_data_cert_other_member`: the PUT endpoint, called
    with member A's client certificate and member B's data certificate,
    returns 403.
  - `test_chain_endpoints_return_intermediates`: each chain endpoint
    returns exactly the issuer path without the root, and the result
    validates to the root. The expected length follows the issuer table:
    one certificate for a network data certificate (signed directly by
    the root), and leaf plus each intermediate for the member, account
    and service data certificates.
  - `test_cert_only_load_validates`: each certificate-only `load` site
    above, fed a certificate file of another identity on disk, raises
    `CertValidationError`; fed the right one, leaves the secret
    validated.
  - `test_requestauth_uses_tls_profile`: `_verify_pod_client_certchain`
    rejects a data certificate presented as a TLS client certificate.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.cert_entry_points_test -v`
Expected: FAIL

- [ ] **Step 3: Implement.** At each entry point, build the
  `ExpectedIdentity` from the values the caller asked for (never from the
  certificate), call `validate`, then cache. Validate a process's own secrets
  right after loading them, with the identity from the process's
  configuration. Search for further entry points with
  `grep -rn "from_string(\|\.download(\|\.load(" byoda svcserver
  dirserver podserver appserver` and wire any found the same way,
  listing them in the commit message.
- [ ] **Step 3a: Write `restart_reload_test.py`.** In a temporary
  directory: create a network and a service with hybrid secrets, sign
  the service contract, discard all objects and the validated-certificate
  cache (a simulated restart), load the network, service and member
  secrets from disk the way the servers do at startup, and verify the
  contract's service and network signatures.
  Run: `uv run python -m unittest tests.integration.restart_reload_test -v`
  Expected: PASS
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.cert_entry_points_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda svcserver dirserver tests/unit/cert_entry_points_test.py
git commit -m "Validate data certificates at every entry point"
```

---

### Task 10: CSR endpoint identity checks

**Files:**
- Modify: `svcserver/routers/member.py` (around line 106),
  `svcserver/routers/app.py` (around lines 97 to 151),
  `dirserver/routers/account.py`, `dirserver/routers/service.py`
- Test: `tests/unit/csr_identity_test.py`

**Interfaces:**
- Consumes: `auth` objects already passed to these handlers;
  `EntityId` parsed from the CSR.

- [ ] **Step 1: Write the failing tests**, calling the route functions
  with stub `auth` objects:
  - `test_member_csr_other_uuid` and `test_member_csr_other_service`:
    403.
  - `test_member_csr_same_identity`: signed.
  - `test_app_data_csr_authenticated`: an authenticated app data renewal
    for the same app ID is signed; for another app ID, 403.
  - `test_account_csr_other_account` and `test_service_csr_other_service`
    on the directory endpoints: 403.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.csr_identity_test -v`
Expected: FAIL

- [ ] **Step 3: Implement** the comparisons in the authenticated branches.
  Unauthenticated new-entity branches are unchanged.
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.csr_identity_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add svcserver dirserver tests/unit/csr_identity_test.py
git commit -m "Check caller identity on CSR endpoints"
```

---

### Task 11: Hybrid data signatures and data contracts

**Files:**
- Modify: `byoda/secrets/data_secret.py` (`sign_message`,
  `verify_message_signature`), `byoda/util/message_signature.py`,
  `byoda/datamodel/schema.py` (`create_signature`, `verify_signature`),
  `tools/sign_data_contract.py`
- Test: `tests/unit/message_signature_test.py`

**Interfaces:**
- Consumes: Task 2 primitives; `Secret.mldsa_public_key`;
  `UnvalidatedSecretError`.
- Produces:
  - `DataSecret.sign_message(self, message: bytes | str, purpose:
    SignaturePurpose) -> HybridSignature`
  - `DataSecret.verify_message_signature(self, message: bytes | str,
    signature: HybridSignature, purpose: SignaturePurpose) -> None`,
    raises `UnvalidatedSecretError` when `validated` is false, and
    `InvalidSignature`
  - `MessageSignature.as_dict() -> dict` with exactly the keys
    `format_version` (3), `hash_algorithm`, `signature`, `pq_algorithm`
    (`'ML-DSA-65'`), `pq_signature`; `from_dict` rejects anything else

- [ ] **Step 1: Write the failing tests:**
  - `test_contract_round_trip`: sign a schema with service then network
    data secrets; `Schema.verify_signature` passes for both types.
  - `test_contract_dict_keys`: `as_dict()` keys and values as above.
  - `test_contract_missing_pq_signature`,
    `test_contract_format_version_1`: `ValueError`.
  - `test_unvalidated_secret_cannot_verify`.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.message_signature_test -v`
Expected: FAIL

- [ ] **Step 3: Implement**, removing the `hash_algorithm` parameter from
  the `DataSecret` methods (SHA-256 is fixed).
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.message_signature_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda tools/sign_data_contract.py tests/unit/message_signature_test.py
git commit -m "Sign data contracts with hybrid signatures"
```

---

### Task 12: Claims format version 3

**Files:**
- Modify: `byoda/datamodel/claim.py` (`CLAIM_FIELDS`,
  `CLAIM_FORMAT_VERSION`, `create_signature`, `_get_bytes`,
  `verify_signature`, `from_model`, `from_dict`, `as_dict`,
  `store_claim`), `byoda/models/content_key.py` (`Claim` model),
  `tools/sign_claims.py`, `tests/collateral/byotube.json`,
  `tests/collateral/addressbook.json`
- Test: `tests/unit/claim_v3_test.py`

**Interfaces:**
- Produces: claims with `signature` (ECDSA, Base64), `pq_signature`
  (ML-DSA, Base64), `signature_format_version` 3; the claim objects in
  both collateral schemas list `pq_signature` as a required string.

- [ ] **Step 1: Write the failing tests:**
  - `test_v3_bytes_are_canonical_json`: `_get_bytes(data, 3)` equals
    `orjson.dumps({'claim': {...}, 'object': {...}},
    option=orjson.OPT_SORT_KEYS)` for a fixture claim, and contains
    neither `signature` nor `pq_signature`.
  - `test_v1_ambiguity_fixed`: two claims whose field values concatenate
    to the same string under version 1 produce different version 3
    bytes.
  - `test_round_trip` through `as_dict`, `from_dict` and the Pydantic
    model.
  - `test_v1_claim_rejected`, `test_missing_pq_signature_rejected`.
  - `test_schemas_require_pq_signature`: both collateral schemas list it
    in the claim object's `required`.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.claim_v3_test -v`
Expected: FAIL

- [ ] **Step 3: Implement.** Version 3's `additional_claim_fields` is
  version 1's list; set `signature_format_version = 3` before building the
  bytes. Remove version 1 support.
- [ ] **Step 4: Run to see them pass, plus the schema tests**

Run: `uv run python -m unittest tests.unit.claim_v3_test tests.unit.asset_reactions_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda tools/sign_claims.py tests/collateral/byotube.json tests/collateral/addressbook.json tests/unit/claim_v3_test.py
git commit -m "Sign claims with format version 3 hybrid signatures"
```

---

### Task 13: AES-256-GCM messages and files

**Files:**
- Create: `byoda/secrets/encryption.py`
- Modify: `byoda/secrets/data_secret.py` (`encrypt`, `decrypt`,
  `encrypt_file`, `decrypt_file`; remove Fernet),
  `byoda/storage/sqlite.py`, `byoda/storage/postgres.py`,
  `byoda/datastore/document_store.py`
- Test: `tests/unit/encryption_test.py`; fixture
  `tests/collateral/pq/legacy-fernet-file.bin`

**Interfaces:**
- Produces:
  - `CHUNK_SIZE: int = 65_536`, `class DecryptionError(ValueError)`
  - `encrypt_message(data_key: bytes, data: bytes, context: str) ->
    bytes`; `decrypt_message(data_key: bytes, blob: bytes, context: str)
    -> bytes`
  - `encrypt_stream(data_key: bytes, fd_in: BinaryIO, fd_out: BinaryIO,
    context: str) -> None`; `decrypt_stream(data_key: bytes, fd_in:
    BinaryIO, fd_out: BinaryIO, context: str) -> None`
  - `DataSecret.encrypt(self, data: bytes, context: str) -> bytes`,
    `decrypt(self, blob: bytes, context: str) -> bytes`,
    `encrypt_file(self, file_in: str, file_out: str, context: str) ->
    None`, `decrypt_file(self, file_in: str, file_out: str, context: str)
    -> None` (decrypts to `file_out + '.tmp'` and renames on success)
  - Contexts used by callers: `sqlite-backup:<database name>`,
    `postgres-backup:<database name>`, `document:<document name>`

- [ ] **Step 1: Write the failing tests** (formats exactly as in the
  spec's Encryption at rest section):
  - `test_message_round_trip`, `test_message_wrong_context`,
    `test_message_tampered`, `test_message_wrong_version`.
  - `test_file_round_trip` for sizes 0, 1, 65,535, 65,536 (exact
    multiple), 65,537 and 200,000 bytes, via `subTest`.
  - `test_empty_file_is_one_final_chunk`.
  - `test_chunk_swapped_from_other_file`: two files encrypted with the
    same key and context; chunk 0 of one put into the other fails.
  - `test_whole_file_other_context`.
  - `test_reordered_dropped_truncated` via `subTest`.
  - `test_data_after_final_chunk`.
  - `test_oversized_chunk_length_rejected_before_read`: a header plus
    `u32le(2**31)` raises `DecryptionError` and reads no more than 4 more
    bytes (wrap `fd_in` to count bytes read).
  - `test_no_output_on_failure`: after a failed `decrypt_file`, neither
    the target nor the `.tmp` file exists.
  - `test_fernet_blob_rejected` (Review Focus 2): a blob made by
    `Fernet(Fernet.generate_key()).encrypt(b'x')` raises `DecryptionError`
    with "unsupported format" in the message, from both `decrypt` and
    `decrypt_file`.
  - `test_legacy_encrypted_file_rejected` (Review Focus 2): a committed
    fixture `tests/collateral/pq/legacy-fernet-file.bin`, written by
    today's `DataSecret.encrypt_file` (`u32le` length, then a Fernet
    token, for three chunks; generate it once from `main` and record the
    method in `tests/collateral/pq/README.md`). `decrypt_file` raises
    `DecryptionError` with "unsupported format", and neither the target
    nor the `.tmp` file exists.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.encryption_test -v`
Expected: FAIL

- [ ] **Step 3: Implement `encryption.py`**, then switch `DataSecret` and
  the three callers to it with the contexts above.
- [ ] **Step 4: Run to see them pass, plus the storage suites**

Run: `uv run python -m unittest tests.unit.encryption_test tests.unit.kv_sqlite_test tests.unit.lite_store_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda tests/unit/encryption_test.py tests/collateral/pq/legacy-fernet-file.bin tests/collateral/pq/README.md
git commit -m "Encrypt at rest with AES-256-GCM and per-file keys"
```

---

### Task 14: Hybrid key wrapping

**Files:**
- Modify: `byoda/secrets/encryption.py` (add wrapping),
  `byoda/secrets/data_secret.py` (`create_shared_key`,
  `load_shared_key`, `_protect_shared_key`, `_unprotect_shared_key`;
  remove `_derive_wrapping_key`'s old algorithm), `tests/unit/secret_test.py`
  (remove the test that wraps for another secret, around lines 702 to 725)
- Create: `tests/collateral/pq/keywrap-vector.json`
- Test: `tests/unit/keywrap_test.py`

**Interfaces:**
- Produces:
  - `WRAP_ALGORITHM: str = 'MLKEM768-ECDHP256-HKDF-SHA256-AESGCM256'`
  - `wrap_data_key(data_key: bytes, ec_pub: EllipticCurvePublicKey,
    kem_pub: MLKEM768PublicKey) -> bytes` (JSON envelope)
  - `unwrap_data_key(envelope: bytes, ec_key: EllipticCurvePrivateKey,
    kem_key: MLKEM768PrivateKey) -> bytes`
  - `DataSecret.create_shared_key(self) -> None` (no `target_secret`)

- [ ] **Step 1: Write the failing tests:**
  - `test_round_trip`.
  - `test_vector`: unwrapping the committed vector with its fixed keys
    gives its data key. Generate the vector once in this task with fixed
    keys and the encapsulation randomness pinned through a test-only hook.
    Record the generation method in the JSON.
  - `test_tamper_each_field`: each Base64 field of the envelope with one
    byte flipped raises `DecryptionError`, via `subTest`.
  - `test_old_algorithm_rejected`: an envelope with
    `ECDH-P256-HKDF-SHA256-AESGCM` raises.
  - `test_mismatched_kem_key`: another ML-KEM key raises, on the
    `kem_public_key_sha256` check.
  - `test_no_target_secret_parameter`: `create_shared_key` accepts no
    arguments.
  - `test_unvalidated_secret_rejected`: `create_shared_key` on a
    `DataSecret` whose `validated` is false raises
    `UnvalidatedSecretError`, and so does `wrap_data_key` called through
    the secret.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.keywrap_test -v`
Expected: FAIL

- [ ] **Step 3: Implement** exactly as in the spec's Key wrapping section,
  with 65-byte uncompressed EC points and the 1,184-byte ML-KEM public
  key in `info`.
- [ ] **Step 4: Run to see them pass, plus the existing secret tests**

Run: `uv run python -m unittest tests.unit.keywrap_test tests.unit.secret_test -v`
Expected: PASS, except the known `test_tls_negotiation` hang (run with
`timeout 240`)

- [ ] **Step 5: Commit**

```bash
git add byoda tests/unit/keywrap_test.py tests/unit/secret_test.py tests/collateral/pq/keywrap-vector.json
git commit -m "Wrap data keys with ECDH P-256 and ML-KEM-768"
```

---

### Task 15: Data-proxy format version 3

**Files:**
- Modify: `byoda/models/data_api_models.py` (`QueryModel`, `UpdatesModel`,
  `check_signature_format_version`), `byoda/datamodel/data_proxy.py`
  (`_create_plaintext`, `create_signature`, `verify_signature`),
  `byoda/datamodel/memberdata.py` (`_get_data_from_pods_recursively`,
  and `MemberData.get`, line 416, which takes `origin_signature` but not
  the PQ signature), `podserver/templates/pydantic-model-rest-apis.py.jinja`
  (line 132, which passes only `query.origin_signature`)
- Test: `tests/unit/data_proxy_v3_test.py`; update `tests/unit/apiproxy_test.py`
  and `tests/unit/nested_filters_test.py` if they assert versions 1 or 2

**Interfaces:**
- Consumes: Task 11 `sign_message` and `verify_message_signature` with
  `SignaturePurpose.DATA_PROXY_REQUEST`; Task 9 `MemberDataSecret.download`
  with `ExpectedIdentity`.
- Produces: `QueryModel.origin_pq_signature: str | None`,
  `UpdatesModel.origin_pq_signature: str | None`;
  `DataProxy.create_signature(...) -> HybridSignature`; version 3 only.

- [ ] **Step 1: Write the failing tests:**
  - `test_v3_plaintext`: equals `orjson.dumps({...},
    option=orjson.OPT_SORT_KEYS)` with `signature_format_version` 3, for
    plain and nested logical filters.
  - `test_round_trip`: `create_signature` then `verify_signature` with the
    origin member's validated data secret.
  - `test_versions_rejected`: none, 1 and 2 raise, both in the Pydantic
    validator and in `verify_signature`.
  - `test_missing_pq_signature_rejected`.
  - `test_memberdata_uses_v3`: `_get_data_from_pods_recursively` builds a
    `QueryModel` with version 3 for both plain and logical filters.
  - `test_forwarded_request_verifies`: a query forwarded by pod A
    through pod B to pod C, using the code generated from the template.
    Pod C receives both `origin_signature` and `origin_pq_signature`,
    verifies them against pod A's data certificate, and rejects the
    request when either is removed or altered.
  - `test_template_passes_pq_signature`: the rendered REST API module
    passes `query.origin_pq_signature` to `MemberData.get`.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.data_proxy_v3_test -v`
Expected: FAIL

- [ ] **Step 3: Implement**, removing versions 1 and 2 and the default.
- [ ] **Step 4: Run to see them pass, plus related suites**

Run: `uv run python -m unittest tests.unit.data_proxy_v3_test tests.unit.nested_filters_test tests.unit.datafilter_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add byoda tests/unit
git commit -m "Sign data-proxy requests with format version 3"
```

---

### Task 16: Tools and the BYO.Tube contract

**Files:**
- Modify: `tools/create_network.py`, `tools/create_service_secrets.py`,
  `tools/sign_csr.py`, `tools/create_csr.py`, `tools/sign_data_contract.py`
  (if not complete after Task 11), `tools/openssl-certchain.sh` (a comment
  saying it checks only the ECDSA path), `tests/collateral/byotube.json`
  (bump the contract version)
- Test: `tests/unit/tools_hybrid_test.py`

**Interfaces:**
- Consumes: Tasks 4, 5, 7 and 11.

- [ ] **Step 1: Write the failing tests**, running each tool with
  `subprocess` against a temporary directory:
  - `create_network.py --new-root` creates a hybrid root, prints the
    fingerprint line, and a second run without the flag reuses it under
    the printed pin (passed as an override).
  - `create_service_secrets.py` creates hybrid service CA and data
    secrets that validate under the root.
  - `create_csr.py` writes one key file with one PEM block for a TLS CSR,
    and three blocks for a data CSR.
  - `sign_data_contract.py` produces a `format_version` 3 signature.
- [ ] **Step 2: Run to see them fail**

Run: `uv run python -m unittest tests.unit.tools_hybrid_test -v`
Expected: FAIL

- [ ] **Step 3: Implement**, then bump the `version` of
  `tests/collateral/byotube.json` by one.
- [ ] **Step 4: Run to see them pass**

Run: `uv run python -m unittest tests.unit.tools_hybrid_test -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add tools tests
git commit -m "Create and sign hybrid secrets and contracts with the tools"
```

The byoda.net pin in `ROOT_CA_FINGERPRINTS` is set when the real root is
created during the network reset, after this plan. That is a one-line
commit with the fingerprint printed by `create_network.py --new-root`.

---

### Task 17: Angie TLS configuration and image

**Files:**
- Modify: `Dockerfile-angie` (`FROM ubuntu:26.10`),
  `podserver/files/angie/angie.conf` (remove line 76 `ssl_ecdh_curve`),
  `podserver/files/virtualserver.conf.jinja2`,
  `svcserver/files/service.conf`, `svcserver/files/api.conf`,
  `docs/files/angie.conf` (remove line 37), `docs/files/angie-service.conf`,
  `docs/files/dirserver-angie-virtualserver.conf`,
  `docs/infrastructure/directoryserver.md`
- Test: `tests/unit/angie_tls_config_test.py`

**Interfaces:**
- Produces: the exact directives from the spec's TLS section in each
  `server` block; `ssl_verify_depth 3` and `proxy_ssl_verify_depth 3`
  everywhere; `$ssl_curve` in every access log format.

- [ ] **Step 1: Write the failing test.** Render
  `virtualserver.conf.jinja2` with the existing test parameters (as
  `tests/unit/angie_jinja_template_test.py` would) and parse every listed
  file:
  - every `server` block that presents a BYODA certificate (its
    `ssl_certificate` path is under the byoda secrets directory) has
    `ssl_protocols TLSv1.3;` and `ssl_ecdh_curve X25519MLKEM768;`;
  - every block with a Let's Encrypt certificate (`$acme_cert_...`) has
    `ssl_ecdh_curve X25519MLKEM768:X25519:secp384r1;`;
  - no `ssl_ecdh_curve` at `http` level; no `secp384r1`-only setting;
  - every `ssl_verify_depth` and `proxy_ssl_verify_depth` is 3;
  - every `log_format` contains `$ssl_curve`.
- [ ] **Step 2: Run to see it fail**

Run: `uv run python -m unittest tests.unit.angie_tls_config_test -v`
Expected: FAIL

- [ ] **Step 3: Implement the config changes.**
- [ ] **Step 4: Run to see it pass, and check the image**

Run: `uv run python -m unittest tests.unit.angie_tls_config_test -v && docker build -f Dockerfile-angie -t byoda-angie:pq . && docker run --rm byoda-angie:pq openssl list -kem-algorithms | grep -c X25519MLKEM768`
Expected: PASS, then `1` or more. If the Angie repository has no Ubuntu
26.10 packages yet, stop and report it; don't change the base image
yourself.

- [ ] **Step 5: Commit**

```bash
git add Dockerfile-angie podserver svcserver docs tests/unit/angie_tls_config_test.py
git commit -m "Require hybrid TLS key exchange on BYODA-certificate servers"
```

---

### Task 18: Integration tests and the scale benchmark

**Files:**
- Create: `tests/integration/tls_hybrid_groups_test.py`,
  `tests/integration/hybrid_benchmark_test.py`
- Modify: the existing functional-flow integration test that creates a
  network, service, account and member, if it needs the pin override

**Interfaces:**
- Consumes: everything above; the `byoda-angie:pq` image from Task 17.

- [ ] **Step 1: Write `tls_hybrid_groups_test.py`.** Start Angie from the
  `byoda-angie:pq` image with a rendered mandatory-hybrid and an
  opportunistic server on `localhost`, using test certificates. For each
  internal connection type (pod to pod, pod to service server, pod to
  directory, service server to directory, Angie to upstream), connect
  with the project's `ApiClient` and assert the access log's `$ssl_curve`
  is `X25519MLKEM768`. For Angie to upstream, the receiving log proves
  nothing about Angie's own outbound connection, so make the upstream a
  separate `openssl s_server` (or a second Angie server with its own
  access log) and assert the group that server records for the
  connection Angie opened is `X25519MLKEM768`. Then connect with
  `openssl s_client -groups X25519:secp384r1` and assert the
  mandatory-hybrid server refuses the handshake and the opportunistic one
  accepts it.
- [ ] **Step 2: Write `hybrid_benchmark_test.py`.** Over 1,000 runs each,
  assert median CPU time under 0.5 ms for `hybrid_verify`, and under 2 ms
  for an uncached member-data path validation. Then run a recursive
  data-proxy query over a fixture of 50 pods twice, once with path
  validation and the cache and once with validation stubbed out, and
  assert that validation adds under 5% to the median CPU time over
  100 queries (the spec's third performance requirement).
- [ ] **Step 3: Run them**

Run: `uv run python -m unittest tests.integration.tls_hybrid_groups_test tests.integration.hybrid_benchmark_test -v`
Expected: PASS

- [ ] **Step 4: Run the existing functional flow** (create network,
  register service, create account and member, sign data contract)
  with hybrid secrets.
Expected: PASS

- [ ] **Step 5: Run the whole unit suite**

Run: `mkdir -p /tmp/pq-unit; for f in tests/unit/*_test.py; do m=$(basename $f .py); timeout -k 5 240 uv run python -m unittest tests.unit.$m > /tmp/pq-unit/$m.log 2>&1; echo "$? $m"; done | tee /tmp/pq-unit/summary.txt`
Expected: return code `0` for every module except those known to depend on
dir.byoda.net or to hang on main (`apiproxy_test`, `auth_test`,
`querycache_test`, `pubsub_test`, `secret_test.test_tls_negotiation`).
Report each exception with its cause, from the module's log in
`/tmp/pq-unit/`.

- [ ] **Step 6: Commit**

```bash
git add tests/integration
git commit -m "Add hybrid TLS group and performance integration tests"
```
