# Hybrid post-quantum cryptography for the new byoda.net network

## Intent

byoda.net gets new network and service secrets, created from scratch. No
one uses the current network or service, so nothing is migrated. Before
those secrets are created, BYODA switches to post-quantum cryptography
wherever it can, without adding new ways for parties to authenticate.

Every protection combines a classical algorithm with a post-quantum one.
If either algorithm is broken, by a quantum computer or by a cryptanalytic
or implementation flaw, the protection still holds through the other.

That guarantee is only as strong as the trust in the keys being checked.
So this design also closes three gaps that would otherwise let an attacker
who breaks only classical cryptography substitute keys: the root CA
download, the missing validation of downloaded data certificates, and the
missing identity check in the member CSR endpoint.

## Goals

- Signatures on data (data contracts, claims, signed data-proxy requests)
  carry an ECDSA P-256 and an ML-DSA-65 signature over the same bytes. A
  verifier accepts only when both verify.
- CA and data certificates are bound by both algorithms. They are accepted
  only when the ECDSA path and the ML-DSA path both verify, up to a
  pinned root CA.
- The network root CA is pinned by its SHA-384 fingerprint, shipped with
  the code. A root CA certificate that doesn't match is never used.
- Every data certificate downloaded from a pod or service server is
  validated against the pinned root before use or caching, including
  checks that it belongs to the member or service that was asked for.
- Every CSR endpoint checks that the authenticated caller is entitled to
  the identity in the CSR.
- Encrypted data at rest is protected by a key that is wrapped with both
  ECDH P-256 and ML-KEM-768, so an attacker must break both.
- The symmetric cipher becomes AES-256-GCM, with a separate key for each
  encrypted file or message.
- TLS uses the hybrid X25519MLKEM768 key exchange, and requires it on every
  server that checks client certificates.
- Fail closed, with no downgrade: a signature, certificate or envelope that
  lacks its post-quantum part, or fails any check, is rejected.

## Non-goals

- New authentication mechanisms. TLS client and server authentication
  stays ECDSA P-256 certificates checked by Angie and by the Python HTTP
  clients. No per-request or per-connection post-quantum challenge.
- Authorizing replacement data certificates with the existing hybrid data
  key. A replacement is authorized as today, by classical TLS client
  authentication (see Known limitations).
- JWTs. They stay ES256 (RS256 still accepted) for now.
- Migrating existing secrets, data or signatures. The current network is
  discarded.
- Post-quantum Let's Encrypt certificates. Let's Encrypt plans to offer them
  around February 2027. Adopting them is a follow-up.
- Certificate renewal. This remains the separate project named in the
  certificate-lifetimes design.

## Known limitations

- **TLS authentication is classical.** If ECDSA P-256 is broken, an
  attacker who is actively in the network path can impersonate a pod or
  server for that connection. The hybrid key exchange still protects
  recorded traffic, and dual signatures still protect signed data, because
  data certificates are validated against the pinned root independently
  of TLS.
- **Certificate issuance is authorized classically.** A CA issues a
  certificate after classical TLS client authentication (or, for a new
  member, after checking that the identity is not yet registered). An
  attacker who breaks ECDSA could impersonate an entity to its CA and get
  a legitimate hybrid certificate with keys of their choosing. The dual
  signatures therefore protect data signed by keys whose certificates were
  issued before such an attack. They don't prevent a new certificate from
  being issued to an attacker who can break classical authentication.

## Constraints

- Libraries: `cryptography` 49 provides ML-DSA-44/65/87 and
  ML-KEM-768/1024, saves their private keys as encrypted PKCS8, adds
  arbitrary non-critical X.509 extensions, and has a path validator
  (`cryptography.x509.verification`). It has no composite or
  alternative-signature support. OpenSSL 3.5 (in the `python:3.14-slim`
  images and on the dev host) supports X25519MLKEM768 and offers it first by
  default; a default Python client was confirmed to offer it first.
  Python 3.14's `ssl` cannot restrict which groups a client offers.
- Angie's image is built on Ubuntu 24.04, whose OpenSSL 3.0 has no
  post-quantum support. It moves to Ubuntu 26.10. Ubuntu 26.10 is an interim
  release, supported until about July 2027.
- Browsers support X25519MLKEM768 but not ML-DSA certificates. Public names
  use Let's Encrypt certificates, which are classical today.
- Scale: hundreds of millions of members and claims. An ML-DSA-65 signature
  is 3,309 bytes, 4,412 bytes in Base64, against about 96 bytes for an
  ECDSA P-256 signature in Base64. That is about 441 GB per 100 million
  claims before replication and indexing. A hybrid data certificate is about
  6 KB, against under 1 KB today.
- This must ship before the new network and service secrets are created.

## Approaches

The open choice was how to attach post-quantum keys to BYODA's
certificates, given that no library we use supports hybrid certificates.

- **A. Hybrid certificates via the X.509 alternative-key extensions
  (chosen).** Each certificate stays an ECDSA P-256 certificate and also
  carries an ML-DSA-65 public key and the issuer's ML-DSA-65 signature, in
  the non-critical extensions X.509 (2019) defines for this. TLS ignores
  them; BYODA's verifier requires both paths. Each algorithm signs over the
  other's key, so neither key can be stripped or swapped by someone who
  breaks only one algorithm. One certificate per secret keeps the file
  layout, the directory APIs and the CSR flow much as they are.
- **B. A second, ML-DSA-only CA hierarchy.** Standard library calls only,
  but twice the certificates, CSRs, endpoints and files. The two
  certificates per entity are bound only by name, so every verifier must
  check that they match. Angie would trust both roots, so TLS would accept
  either certificate and be as weak as the weaker algorithm.
- **C. IETF composite certificates.** Dropped: still a draft, unsupported
  by `cryptography` and OpenSSL, and unusable in TLS.

A was chosen because it best meets the goal: the binding between the two
algorithms is built into every certificate, there is no single-algorithm
certificate to downgrade to, and TLS is not weakened.

## Design

### Algorithms

| Purpose | Classical | Post-quantum | Combined how |
|---|---|---|---|
| Certificate and CSR signatures | ECDSA P-256 / SHA-256 | ML-DSA-65 | Both required |
| Data signatures | ECDSA P-256 / SHA-256 | ML-DSA-65 | Both required |
| Key wrapping at rest | ECDH P-256 | ML-KEM-768 | Both secrets into one KDF |
| Bulk encryption | AES-256-GCM | (symmetric) | n/a |
| TLS key exchange | X25519 | ML-KEM-768 | X25519MLKEM768 |

ML-DSA-65 and ML-KEM-768 are NIST category 3 (my call). ML-DSA-44 would
cut signatures to 2,420 bytes at category 2, if claim storage proves too
large.

### Root CA pinning

The SHA-384 fingerprint of the DER-encoded network root CA certificate is
the trust anchor (RFC 5280, section 6.1.1).

- The fingerprint for byoda.net is a constant in the code, set when the new
  root CA is created. A config setting may override it for test networks.
  The fingerprint is not read from the network or from the certificate
  being checked.
- `Network` (`byoda/datamodel/network.py`, around line 325) checks the
  fingerprint of the root CA certificate whether it was loaded from local
  storage or downloaded, before it is saved or used. On a mismatch it
  raises an error and does not save the certificate.
- A matching root CA certificate must also carry valid ECDSA and ML-DSA
  self-signatures, and the CA profile below.
- The root CA file given to Angie (`ssl_client_certificate`) and to the
  HTTP clients is the same pinned file.
- `tools/create_network.py` prints the fingerprint of a new root CA so it
  can be committed.

### Hybrid certificates

Certificates of the following get the alternative-key extensions:

- the network root CA and every intermediate CA (network accounts,
  network services, service, members, apps CAs);
- every data certificate (network, service, account, member, app data).

TLS end-entity certificates (account, member, service, app TLS secrets) do
not. Nothing checks a post-quantum path during a TLS handshake, so an
ML-DSA key in them would add size and key management without adding
protection (my call). Their issuing CAs are still hybrid.

Extensions, all non-critical, as defined in ITU-T X.509 (10/2019):

- `subjectAltPublicKeyInfo` (2.5.29.72): the subject's ML-DSA-65
  SubjectPublicKeyInfo.
- `altSignatureAlgorithm` (2.5.29.73): the ML-DSA-65 AlgorithmIdentifier.
- `altSignatureValue` (2.5.29.74): the issuer's ML-DSA-65 signature.

The alternative signature is computed over the DER encoding of the
`PreTbsCertificate`:

```asn1
PreTbsCertificate ::= SEQUENCE {
    version          [0] EXPLICIT Version DEFAULT v1,
    serialNumber         CertificateSerialNumber,
    -- the TBSCertificate "signature" AlgorithmIdentifier is omitted
    issuer               Name,
    validity             Validity,
    subject              Name,
    subjectPublicKeyInfo SubjectPublicKeyInfo,
    issuerUniqueID   [1] IMPLICIT UniqueIdentifier OPTIONAL,
    subjectUniqueID  [2] IMPLICIT UniqueIdentifier OPTIONAL,
    extensions       [3] EXPLICIT Extensions OPTIONAL
    -- extensions excludes altSignatureValue, and keeps the remaining
    -- extensions in their original order
}
```

Signing order:

1. Build the TBSCertificate with every extension except
   `altSignatureValue`, including `altSignatureAlgorithm`.
2. Encode the `PreTbsCertificate` from it and sign that with the issuer's
   ML-DSA-65 key.
3. Add `altSignatureValue` as the last extension and sign the full
   TBSCertificate with the issuer's ECDSA key.

The ECDSA signature covers the ML-DSA key and signature, and the ML-DSA
signature covers the ECDSA key.

`cryptography` cannot build or parse a `PreTbsCertificate`, so this needs
DER handling. The builder may use an ASN.1 library in Python or the existing
Rust native module (`native/byoda_native`, which could use the RustCrypto
`x509-cert` crate). The encoding must be byte-for-byte reproducible.

Independent test vectors are required: certificates and CSRs with
alternative signatures produced by Bouncy Castle (its X.509 builders
support alternative signatures), which BYODA's code must verify, and
certificates produced by BYODA's code, which Bouncy Castle must verify. The
vectors are committed under `tests/collateral/`.

### Validation profiles

Which checks apply depends on what the certificate is expected to be, as
the caller states it. It is never inferred from the extensions the
presented certificate happens to have.

| Profile | ECDSA path | ML-DSA path | Used for |
|---|---|---|---|
| Root CA | Required | Required | The pinned trust anchor |
| Intermediate CA | Required | Required | Every CA between root and leaf |
| Data leaf | Required | Required | Data certificates |
| TLS leaf | Required | Not checked | TLS certificates of accounts, members, services, apps |

For every link in the path, validation checks:

- the ECDSA signature by the issuer, and for hybrid profiles the ML-DSA
  signature by the issuer's `subjectAltPublicKeyInfo` key;
- that all three extensions are present on hybrid profiles, and that the
  alternative key and algorithm are ML-DSA-65;
- the validity period at the time of checking;
- for CAs: `basicConstraints` CA true and its path-length limit;
  `keyUsage` keyCertSign;
- for data leaves: `basicConstraints` CA false; `keyUsage` as set by
  `DataSecret`;
- that the path ends at the pinned root CA, within the maximum depth of 5.

Validation fails closed: any failed check raises an error.
`validate_python_cryptography` currently catches and ignores
`VerificationError` (`byoda/secrets/secret.py`, line 482); that is removed.
If `cryptography`'s path validator rejects BYODA's certificates for reasons
such as missing extended key usage, the builder uses its extension
policies, or a path walk of its own, but never ignores the error.
`validate_with_openssl` checks only the ECDSA path, because OpenSSL doesn't
know the alternative extensions, so it is never the only check.

### Validating downloaded data certificates

Today, downloaded data certificates are not validated against the CA path.
`Secret.validate` is called only by tests. `DataSecret.download` and
`MemberDataSecret.download` trust a certificate because it arrived over a
TLS connection, and take the common name from the certificate itself.

New behavior, for every download and cache of a data certificate
(`byoda/secrets/secret.py` `Secret.download`, `byoda/secrets/data_secret.py`,
`byoda/secrets/member_data_secret.py`, and the equivalents for service,
account and app data secrets):

- The caller states what it expects: the profile (data leaf), the entity
  type, the entity ID (member, account or service UUID or ID), the service
  ID where applicable, and the network.
- The certificate and its chain are validated against the pinned root with
  the data leaf profile.
- The common name must equal the expected common name built from those
  values (for example `MemberDataSecret.create_common_name`), and must be
  issued by the CA that issues that entity type. A valid certificate of a
  different member, service or purpose is rejected.
- Only validated certificates are cached by fingerprint. A cache hit is
  only used for the identity it was validated for.

The same validation applies to data certificate chains returned by CSR
endpoints, such as `service_data_cert_chain` from the member registration
endpoint.

### CSRs and issuance

A CSR for a hybrid certificate carries the subject's ML-DSA key in
`subjectAltPublicKeyInfo` and `altSignatureAlgorithm`, and an
`altSignatureValue` made with the subject's ML-DSA key over the
CertificationRequestInfo without `altSignatureValue`, encoded as for
certificates. This proves possession of the ML-DSA private key.

`CaSecret.review_csr_crypto` keeps today's EC P-256 and ECDSA/SHA-256
checks. For CSRs that become CA or data certificates, it requires the
alternative key to be ML-DSA-65 and verifies the alternative signature.
CSRs for TLS leaves must not carry the extensions. `sign_csr` copies the
subject's alternative key into the certificate and adds the issuer's
alternative signature.

Identity: every CSR endpoint checks that the caller is entitled to the
identity in the CSR.

- Member registration (`svcserver/routers/member.py`, around line 106):
  when the caller is authenticated, the member UUID and service ID of the
  client certificate must equal those in the CSR. Today they are not
  compared.
- The directory server's account and service endpoints and the service
  server's app endpoint are checked for the same comparison and fixed
  where it is missing.
- The unauthenticated new-member path keeps its current rule: the identity
  must not yet be registered.

This applies to every CSR endpoint and tool: the directory server's account
and service endpoints, the service server's member and app endpoints,
`tools/create_network.py`, `tools/create_service_secrets.py` and
`tools/sign_csr.py`.

### Private keys

Each hybrid secret gets a second private key file: its ML-DSA-65 key. Data
secrets also get a third: an ML-KEM-768 key, for encryption only. The
ML-KEM public key never needs a certificate, because data is encrypted only
to the secret's own key pair: every call to `create_shared_key` and
`load_shared_key` is for the account's or member's own backups. All keys are
stored as encrypted PKCS8 PEM, with the same password and storage driver as
today's EC key. File names follow the existing pattern with a suffix
(builder's choice, for example `-mldsa-key.pem` and `-mlkem-key.pem`).

Consistency rules:

- Saving writes every key file, and the certificate, to temporary names
  first and renames them only after all writes succeeded. A failed save
  leaves the previous set intact.
- Loading a hybrid secret requires every key file. A missing file raises an
  error. There is no fallback to classical-only operation.
- On load, each private key must match its public key: the EC key the
  certificate's public key, the ML-DSA key its `subjectAltPublicKeyInfo`.
  The ML-KEM key must match the ML-KEM public key recorded in the protected
  shared key's envelope (see Key wrapping).
- Restoring a secret from backup restores all of its files together. A
  restore with a missing or mismatched file fails with an error that names
  the file.
- `save_tmp_private_key`, which writes an unencrypted key for Angie, writes
  only the EC key. It must never write an ML-DSA or ML-KEM key.

### Data signatures

Both algorithms sign the same bytes, which name the purpose and the format
version:

```text
signed_bytes = "BYODA-SIG" || 0x00
               || u8(len(purpose)) || purpose
               || u16be(format_version)
               || message
```

Purposes are ASCII strings: `data-contract`, `claim`, `data-proxy-request`.
ECDSA signs SHA-256 of `signed_bytes`. ML-DSA signs `signed_bytes` with the
purpose as its context string. A signature made for one purpose or version
fails for any other.

`DataSecret.sign_message` takes the purpose and returns both signatures.
`verify_message_signature` takes the expected purpose and version and
requires both signatures.

Formats, all with a new version, since nothing old needs to be read:

- `MessageSignature.as_dict` (data contracts) adds `pq_signature` and
  `pq_algorithm` next to `signature` and `hash_algorithm`, and a
  `format_version` of 3.
- Claims add the ML-DSA signature next to `signature`, with
  `signature_format_version` 3. Claim fields are defined in the service
  schemas, so the claim objects in `tests/collateral/byotube.json` and
  `tests/collateral/addressbook.json` gain a required `pq_signature`
  field. The BYO.Tube contract gets a new version, signed with the new
  hybrid network and service data secrets (my call). Repos that create or
  store claims through these libraries, such as byomod and byotube, need
  the same field.
- Data-proxy requests carry the ML-DSA signature with
  `signature_format_version` 3. `DataProxy.verify_signature` accepts only
  version 3; versions 1 and 2 are removed.

Verification rejects a signature that lacks its post-quantum part, whatever
version it claims.

### Encryption at rest

Fernet is replaced by AES-256-GCM. The data key (today's shared key)
becomes 32 random bytes. It is never used directly to encrypt: every file
and message gets its own key derived from it.

Messages (`encrypt`/`decrypt`, used by the document store):

```text
salt     = 16 random bytes
msg_key  = HKDF-SHA256(ikm=data_key, salt=salt, info="BYODA-MSG-v1", L=32)
nonce    = 12 random bytes
aad      = u8(1) || salt
output   = u8(1) || salt || nonce || AES-256-GCM(msg_key, nonce, data, aad)
```

Files (`encrypt_file`/`decrypt_file`, used by SQLite and Postgres backups):

```text
header    = "BYODAENC" || u8(1) || file_id         (file_id: 32 random bytes)
file_key  = HKDF-SHA256(ikm=data_key, salt=file_id, info="BYODA-FILE-v1",
                        L=32)
chunk i   = u32le(len(ct)) || ct
ct        = AES-256-GCM(file_key, nonce_i, plaintext_i, aad_i)
nonce_i   = u32be(0) || u64be(i)
aad_i     = header || u64be(i) || u8(final)
```

- `final` is 1 on the last chunk and 0 on all others. The writer reads one
  chunk ahead to know which is last.
- An empty file is a single empty chunk with `final` 1.
- Decryption rejects: a wrong magic or version; a chunk that fails
  authentication; end of file before a chunk with `final` 1; any data
  after it.
- Because each file has its own key and the header is in every chunk's
  associated data, a chunk can't be moved to another file, reordered,
  dropped or truncated without detection.

### Key wrapping

The data key is wrapped for the secret's own key pair with both algorithms.

```text
eph        = new ECDH P-256 key pair
ss_ec      = ECDH(eph.private, recipient EC public key)       (32 bytes)
(ss_kem, ct_kem) = ML-KEM-768.Encaps(recipient ML-KEM public key)
                                       (32 bytes, 1,088 bytes)
info       = "BYODA-KEYWRAP-v1" || ct_kem || eph_pub || rcpt_ec_pub
             || rcpt_kem_pub
wrap_key   = HKDF-SHA256(ikm = ss_kem || ss_ec, salt = 32 zero bytes,
                         info = info, L = 32)
nonce      = 12 random bytes
wrapped    = AES-256-GCM(wrap_key, nonce, data_key,
                         aad = "MLKEM768-ECDHP256-HKDF-SHA256-AESGCM256")
```

EC public keys are 65-byte uncompressed points. The ML-KEM public key is its
1,184-byte FIPS 203 encoding. Every field has a fixed length, so the
concatenation is unambiguous.

The envelope stays JSON, with Base64 fields: `algorithm`
(`MLKEM768-ECDHP256-HKDF-SHA256-AESGCM256`), `ephemeral_public_key`,
`kem_ciphertext`, `recipient_kem_public_key_sha256`, `nonce` and
`ciphertext`. Unwrapping checks that the SHA-256 of its own ML-KEM public
key matches, and rejects any other algorithm, including today's
`ECDH-P256-HKDF-SHA256-AESGCM`.

Test vectors with fixed keys and randomness are committed under
`tests/collateral/`.

Affected callers: SQLite and Postgres backups (`byoda/storage/sqlite.py`,
`byoda/storage/postgres.py`), the document store
(`byoda/datastore/document_store.py`), and the protected shared key of
accounts and members.

### TLS

Angie, on Ubuntu 26.10, has two kinds of server:

- **Mandatory hybrid:** servers that check client certificates
  (`ssl_verify_client on` or `optional`), which serve mTLS between pods,
  services and the directory. TLS 1.3 only, groups `X25519MLKEM768` only.
  All their clients are our own Python code, so no classical fallback is
  needed, and a client that can't negotiate the hybrid group fails. This
  is where the hybrid requirement is enforced, since Python clients can't
  restrict what they offer.
- **Opportunistic hybrid:** all other servers, including those with Let's
  Encrypt certificates and the pod server that presents a BYODA certificate
  with `ssl_verify_client off`. Groups `X25519MLKEM768:X25519:secp384r1`,
  with TLS 1.2 kept for clients that lack hybrid support (my call; tighten
  them once their clients are known to be ours).
- Upstream connections from Angie (`proxy_ssl_*`): offer `X25519MLKEM768`
  first. Where the upstream is one of our mandatory-hybrid servers, offer
  only `X25519MLKEM768`.
- Access logs include `$ssl_curve`, so the negotiated group can be checked
  in production.

Files to update include `podserver/files/angie/angie.conf`,
`podserver/files/virtualserver.conf.jinja2`,
`svcserver/files/service.conf`, `svcserver/files/api.conf`,
`docs/files/angie.conf` and the directory-server Angie configuration
(`docs/files/dirserver-angie-virtualserver.conf`,
`docs/infrastructure/directoryserver.md`).

Python clients (`ApiClient`, the websocket clients, `updates_listener`)
offer X25519MLKEM768 first through OpenSSL 3.5's defaults. When the Python
version provides a way to set the client group list, set it explicitly.

## Testing

Unit tests, under `tests/unit`:

- Root CA pinning: a matching root is accepted; a valid, independently
  generated hybrid root is rejected, whether downloaded or found in local
  storage, and is not saved.
- Hybrid certificate issue and validation, root to data certificate, for
  every profile.
- Path rejection cases: a tampered ECDSA signature; a tampered ML-DSA
  signature; a valid ML-DSA path with an invalid ECDSA path, and the
  reverse; each of the three extensions removed; an extension copied from
  another certificate; an ML-DSA key of the wrong parameter set; an expired
  intermediate; a violated path-length or CA constraint; a chain longer
  than 5.
- Profile selection: a TLS leaf presented where a data leaf is expected is
  rejected; a data leaf without extensions is rejected, not validated as a
  TLS leaf.
- Downloaded data certificates: a valid hybrid certificate of another
  member, another service or another purpose is rejected, and is not
  cached.
- Independent encodings: the Bouncy Castle vectors verify; certificates
  produced by BYODA verify in Bouncy Castle (this check may run as an
  integration test if it needs a JVM).
- CSRs: no alternative key; a bad alternative signature; extensions on a
  TLS CSR; an authenticated member requesting a certificate for another
  member UUID or service ID.
- Data signatures: round trip for each purpose; rejection when either
  signature is missing or tampered; a signature replayed under another
  purpose or version; format versions 1 and 2.
- Messages: round trip; tampering; the wrong version.
- Files: round trip; a chunk swapped in from another file encrypted with
  the same data key; reordered, dropped and truncated chunks; an empty
  file; a file that is an exact multiple of the chunk size; data after the
  final chunk.
- Key wrapping: the test vectors; tampering of each envelope field; the old
  algorithm rejected; a mismatched ML-KEM key.
- Private keys: a missing key file; mismatched key pairs; a failed save
  leaves the previous files intact; `save_tmp_private_key` writes only the
  EC key.

Integration tests, under `tests/integration`:

- For every internal connection type (pod to pod, pod to service server,
  pod to directory, service server to directory, Angie to upstream), the
  negotiated group is X25519MLKEM768. A client offering only classical
  groups is rejected by every mandatory-hybrid server.
- The existing functional flow (create network, register service, create
  account and member, sign data contract) passes with hybrid secrets.

## Left to the builder

- The ASN.1 library for `PreTbsCertificate` handling, Python or Rust.
- The file names for the additional private keys.
- How to structure the code: for example a `HybridSignature` helper and a
  `CertValidator` with one method per profile, used by `Secret`,
  `CaSecret` and `DataSecret`.
- Whether `cryptography`'s path validator, with its extension policies, can
  serve the ECDSA path, or a path walk of its own is needed.

## Follow-ups

- When Let's Encrypt issues post-quantum certificates, configure Angie with
  both a classical and a post-quantum Let's Encrypt certificate on browser
  endpoints.
- Hybrid TLS authentication, when a TLS stack supports hybrid certificates.
- Authorizing replacement data certificates with the existing hybrid data
  key.
- JWTs.
- The next Angie base image, before Ubuntu 26.10 support ends.
