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
So this design also closes the gaps that would otherwise let an attacker
who breaks only classical cryptography substitute keys: the unpinned root
CA, data certificates that are never validated, and missing identity
checks when certificates are issued or accepted.

## Goals

- Signatures on data (data contracts, claims, signed data-proxy requests)
  carry an ECDSA P-256 and an ML-DSA-65 signature over the same bytes. A
  verifier accepts only when both verify.
- CA and data certificates are bound by both algorithms. They are accepted
  only when the ECDSA path and the ML-DSA path both verify, up to a
  pinned root CA.
- The network root CA is pinned by its SHA-384 fingerprint, shipped with
  the code. A root CA certificate that doesn't match is never used.
- Every data certificate that enters a process, by download, upload, API
  response or local load, is validated against the pinned root before use
  or caching, including checks that it belongs to the expected entity and
  was issued by the expected CA.
- Every CSR endpoint checks that the authenticated caller is entitled to
  the identity in the CSR.
- Encrypted data at rest is protected by a key that is wrapped with both
  ECDH P-256 and ML-KEM-768, so an attacker must break both.
- The symmetric cipher becomes AES-256-GCM, with a separate key for each
  encrypted file or message.
- TLS uses the hybrid X25519MLKEM768 key exchange, and requires it on every
  server that presents a BYODA CA certificate.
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
- **dir.byoda.net offers hybrid key exchange but cannot require it.** It
  presents a Let's Encrypt certificate and also serves non-BYODA clients,
  so it allows classical key exchange. Forcing a downgrade requires
  breaking the classical handshake signature during the connection, which
  is the same live attack as in the first limitation.

## Constraints

- Libraries: `cryptography` 49 provides ML-DSA-44/65/87 and
  ML-KEM-768/1024, saves their private keys as encrypted PKCS8, adds
  arbitrary non-critical X.509 extensions, and has a path validator
  (`cryptography.x509.verification`). It has no composite or
  alternative-signature support. OpenSSL 3.5 (in the `python:3.14-slim`
  images and on the dev host) supports X25519MLKEM768 and offers it first by
  default; a default Python client was confirmed to offer it first.
  Python 3.14's `ssl` cannot restrict which groups a client offers.
- Angie's image (`Dockerfile-angie`) is built on Ubuntu 24.04, whose
  OpenSSL 3.0 has no post-quantum support. It moves to Ubuntu 26.10, an
  interim release supported until about July 2027.
- Browsers support X25519MLKEM768 but not ML-DSA certificates, and don't
  trust BYODA's CAs. Public names use Let's Encrypt certificates, which are
  classical today.
- This must ship before the new network and service secrets are created.

### Scale budget

At hundreds of millions of members and claims, and billions of signed
requests:

| Item | Today | Hybrid |
|---|---|---|
| Signature, Base64 | ~96 bytes | ~96 + 4,412 bytes |
| Claim storage per 100 million claims, before replication and indexes | ~10 GB of signatures | ~451 GB of signatures |
| Data certificate | < 1 KB | ~6 KB |
| Signed data-proxy request overhead | ~96 bytes | ~4.5 KB |
| CPU per signature verification | 1 ECDSA verify | 1 ECDSA + 1 ML-DSA-65 verify |
| CPU per data-certificate path validation | 0 (not done today) | up to 4 ECDSA + 4 ML-DSA verifies, on cache miss only |

ML-DSA-65 verification costs roughly the same order as ECDSA P-256
verification (around 0.1 ms on current x86 servers). Budgets the
implementation must meet, measured by a benchmark in `tests/integration`:

- Verifying one hybrid signature: under 0.5 ms of CPU.
- Validating one uncached data-certificate path: under 2 ms of CPU.
- The validated-certificate cache hit rate on recursive data-proxy queries
  is high enough that path validation adds under 5% to their median CPU.

The parameter sets are decided: ML-DSA-65 and ML-KEM-768 (NIST category
3), approved with this design. Moving to ML-DSA-44 to cut storage would
need a new design decision and a new signature format version.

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

### Root CA pinning

The SHA-384 fingerprint of the DER-encoded network root CA certificate is
the trust anchor (RFC 5280, section 6.1.1).

- The fingerprint for byoda.net is a constant in the code, committed once
  the new root CA is created. A config setting may override it for test
  networks. It is never read from the network or from the certificate
  being checked.
- Pinning lives in `NetworkRootCaSecret`
  (`byoda/secrets/networkrootca_secret.py`), not in `Network`, so every
  path is covered: `load`, `from_string` and `save` check the fingerprint
  before the certificate is used or written. This covers `Network`'s
  download and local load (`byoda/datamodel/network.py`, around lines 149
  to 202 and 325 to 367) and tools that load the root directly, such as
  `tools/create_service_secrets.py`.
- A matching root CA certificate must also carry valid ECDSA and ML-DSA
  self-signatures, and pass the root CA profile below.
- Creating a new root is the only path that skips the pin.
  `tools/create_network.py` creates it with an explicit `--new-root` flag,
  prints its fingerprint, and pins the rest of that run to it. Without the
  flag, the tool refuses to create a root.
- `NetworkRootCaSecret.save` overrides `Secret.save` and today writes only
  the certificate and the EC key. It must persist the full private key
  bundle (see Private keys).
- The root CA file given to Angie (`ssl_client_certificate`) and to the
  HTTP clients is the same pinned file.

### Hybrid certificates

Certificates of the following get the alternative-key extensions:

- the network root CA and every intermediate CA (network accounts,
  network services, service, members, apps CAs);
- every data certificate (network, service, account, member, app data).

TLS end-entity certificates (account, member, service, app TLS secrets) do
not. Nothing checks a post-quantum path during a TLS handshake, so an
ML-DSA key in them would add size and key management without adding
protection. Their issuing CAs are still hybrid.

Extensions, all non-critical, as defined in ITU-T X.509 (10/2019):

| Extension | OID | extnValue contains (DER) |
|---|---|---|
| `subjectAltPublicKeyInfo` | 2.5.29.72 | the subject's ML-DSA-65 `SubjectPublicKeyInfo` |
| `altSignatureAlgorithm` | 2.5.29.73 | `AlgorithmIdentifier` with OID 2.16.840.1.101.3.4.3.18 (ML-DSA-65), parameters absent |
| `altSignatureValue` | 2.5.29.74 | the issuer's ML-DSA-65 signature as a `BIT STRING` |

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

The two reviews of this design disagreed on whether the `signature` field
is omitted. Bouncy Castle 1.87 omits it
(`V3TBSCertificateGenerator.generatePreTBSCertificate`), keeps the other
extensions in their order and removes only `altSignatureValue`, and its
certificates verify against an independent Python encoding of the block
above (`tools/pq-vectors/README.md`). The ML-DSA signatures on certificates
and CSRs use an empty ML-DSA context, as Bouncy Castle does; only data
signatures carry a purpose context.

Signing order:

1. Build the TBSCertificate with every extension except
   `altSignatureValue`, including `altSignatureAlgorithm`, in this order:
   the existing extensions, then `subjectAltPublicKeyInfo`, then
   `altSignatureAlgorithm`.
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
alternative signatures produced by Bouncy Castle, which BYODA's code must
verify, and certificates and CSRs produced by BYODA's code, which Bouncy
Castle must verify. The vectors are committed under `tests/collateral/`.

### Validation profiles

Which checks apply depends on what the certificate is expected to be, as
the caller states it. It is never inferred from the extensions the
presented certificate happens to have.

| Profile | ECDSA path | ML-DSA path | Leaf constraints |
|---|---|---|---|
| Root CA | Required | Required | CA true; keyCertSign |
| Intermediate CA | Required | Required | CA true; keyCertSign; path length honored |
| Data leaf | Required | Required | CA false; keyUsage as set by `DataSecret`; no serverAuth or clientAuth EKU |
| TLS leaf | Required | Not checked | CA false; digitalSignature; serverAuth and/or clientAuth EKU as the role needs |

All validation goes through one implementation, a `CertValidator` with one
entry point per profile. `Secret.validate` takes the profile as a required
argument. `RequestAuth._verify_pod_client_certchain`
(`byoda/requestauth/requestauth.py`, around lines 546 to 599) uses the
TLS leaf profile of the same validator instead of its own path check.

For every link in the path, validation checks:

- the issuer's subject name equals the certificate's issuer name;
- the certificate's authority key identifier equals the issuer's subject
  key identifier (issuance must add both to every certificate);
- the ECDSA signature by the issuer, and for hybrid profiles the ML-DSA
  signature by the issuer's `subjectAltPublicKeyInfo` key;
- on hybrid profiles: all three alternative extensions are present, and
  the alternative key and algorithm are ML-DSA-65;
- no duplicate extensions, and no critical extension the validator doesn't
  know;
- the validity period at the time of checking;
- CA certificates: `basicConstraints` CA true, `keyUsage` keyCertSign, and
  the number of CAs below it within its `pathLenConstraint`;
- the leaf constraints of the profile, from the table above;
- the immediate issuer is the CA expected for the entity (see below);
- the path ends at the pinned root CA, with at most 3 intermediate CAs
  between the root and the leaf.

Validation fails closed: any failed check raises an error.
`validate_python_cryptography` currently catches and ignores
`VerificationError` (`byoda/secrets/secret.py`, line 482); that is removed.
If `cryptography`'s path validator rejects BYODA's certificates for reasons
such as missing extended key usage, the builder uses its extension
policies, or a path walk of its own, but never ignores the error.
`validate_with_openssl` and `tools/openssl-certchain.sh` check only the
ECDSA path, because OpenSSL doesn't know the alternative extensions, so
they are never the only check.

### Expected identity and issuer

Each validation states the expected identity: the profile, the entity type,
the entity ID (member or account UUID, service ID, app ID), the service ID
where applicable, and the network. Validation checks that:

- the leaf's common name equals the common name built from those values,
  with the existing `create_common_name` helpers;
- the immediate issuer is the CA that issues that entity type:

| Leaf | Immediate issuer |
|---|---|
| Network data | Network root CA |
| Account data, account TLS | Network accounts CA |
| Service CA | Network services CA |
| Service data, service TLS | The service CA of the same service ID |
| Members CA, apps CA | The service CA of the same service ID |
| Member data, member TLS | The members CA of the same service ID |
| App data, app TLS | The apps CA of the same service ID |

So a certificate with the expected common name, issued by another service's
members CA under the same root, is rejected.

### Where certificates enter a process

Today, data certificates are never validated against the CA path.
`Secret.validate` is called only by tests, and the download and load paths
trust a certificate because it arrived over a TLS connection or from local
storage.

Every place where a certificate enters a process calls the validator with
an expected identity before the certificate is used or cached. The known
places are:

- `Secret.download`, `DataSecret.download`, `MemberDataSecret.download`
  (`byoda/secrets/secret.py`, `data_secret.py`, `member_data_secret.py`);
- `Network.load_network_secrets` for the network data certificate
  (`byoda/datamodel/network.py`, around lines 325 to 367);
- `Service.get_csr_signature` and `Service.download_data_secret`
  (`byoda/datamodel/service.py`, around lines 540 and 802);
- `Member.update_registration` and `Member.download_secret`
  (`byoda/datamodel/member.py`, around lines 716, 804 and 969);
- `Account._create_secret` (`byoda/datamodel/account.py`, around line 232);
- the app data certificate cache (`byoda/secrets/app_data_secret.py`,
  around lines 155 to 190);
- the PUT endpoints that accept an uploaded data certificate: service data
  (`dirserver/routers/service.py`, around line 342) and member data
  (`svcserver/routers/member.py`, around line 218). Their expected
  identity is the authenticated caller;
- data certificate chains returned by CSR endpoints.

`from_string` itself stays a parser. To make a missed call site fail
rather than silently trust, a secret built by `from_string` or by a
certificate-only `load` is marked unvalidated, and `verify_message_signature`
and key wrapping refuse an unvalidated secret. The builder adds any further
entry points found while implementing.

Endpoints that return a data certificate "chain" return only the leaf
today (`svcserver/routers/member.py` line 162, `dirserver/routers/account.py`
line 160, `dirserver/routers/service.py` line 292). They return the leaf
and its intermediate CAs, without the root, so callers can validate to the
pinned root.

### Validated-certificate cache

`config.data_certs`, keyed by fingerprint and `IdType` (`byoda/config.py`,
line 141), is replaced by a cache of validated certificates:

- key: (SHA-256 fingerprint, profile, entity type, entity ID, service ID,
  network);
- value: the certificate, its chain and the earliest `not_after` in the
  path;
- on each hit, the cached `not_after` is compared with the current time,
  and an expired entry is removed and revalidated;
- bounded size with least-recently-used eviction (builder's choice of
  size, sized for the scale budget above).

A certificate validated for one identity is never returned for another.

### CSRs and issuance

A CSR for a hybrid certificate carries `subjectAltPublicKeyInfo`,
`altSignatureAlgorithm` and `altSignatureValue` as three separate CSR
attributes (not inside `extensionRequest`), each with the extension's OID
as the attribute type, as Bouncy Castle's
`PKCS10CertificationRequestBuilder` encodes them. `altSignatureValue` is
made with the subject's ML-DSA key over the `CertificationRequestInfo`
with the `altSignatureValue` attribute removed, and is confirmed against
Bouncy Castle with the same test vectors. This proves possession of the ML-DSA private key.

The CA selects the expected profile from the entity type in the CSR's
common name, which `review_commonname` already parses (for example a
members-data name versus a member name). It never selects it from the
extensions present.

- `CaSecret.review_csr_crypto` becomes an instance method that takes the
  expected profile. It keeps today's EC P-256 and ECDSA/SHA-256 checks.
  For the CA and data leaf profiles it requires the alternative key to be
  ML-DSA-65 and verifies the alternative signature. For the TLS leaf
  profile it rejects CSRs that carry the extensions.
- `sign_csr` always runs the common name review and `review_csr_crypto`
  with the profile, including when `expire` is given.
- `sign_csr` copies the subject's alternative key into the certificate,
  adds the issuer's alternative signature, and adds subject and authority
  key identifiers.
- For CA certificates, `sign_csr` sets `pathLenConstraint` to one less than
  the issuing CA's own limit, instead of today's `path_length=None`
  (`byoda/secrets/ca_secret.py`, around lines 401 to 455).

Identity: every CSR endpoint checks that the caller is entitled to the
identity in the CSR.

- Member registration (`svcserver/routers/member.py`, around line 106):
  when the caller is authenticated, the member UUID and service ID of the
  client certificate must equal those in the CSR. Today they are not
  compared.
- App registration (`svcserver/routers/app.py`, around lines 97 to 151):
  the authenticated path accepts both app and app data CSRs, and the app
  ID and service ID of the client certificate must equal those in the CSR.
  Today it accepts only app CSRs, so an app data renewal falls into the
  unauthenticated path.
- The directory server's account and service endpoints are checked for the
  same comparison and fixed where it is missing.
- The unauthenticated new-entity paths keep their current rule: the
  identity must not yet be registered.

Tools that create or sign CSRs follow the same rules:
`tools/create_network.py`, `tools/create_service_secrets.py`,
`tools/sign_csr.py` and `tools/create_csr.py`.

### Private keys

A hybrid secret has two private keys, EC and ML-DSA-65. A data secret has a
third, ML-KEM-768, for encryption only. All of a secret's private keys are
stored in its one existing key file, as consecutive encrypted PKCS8 PEM
blocks in a fixed order (EC, ML-DSA, ML-KEM), with the same password and
storage driver as today.

- Because it is one file, saving the keys is one write: a temporary file
  and a rename on local storage, and a single object write on cloud
  storage. The certificate is written after the key file. A crash between
  the two writes is detected on load by the match check below.
- `load(with_private_key=True)` requires every key the secret's type has,
  and checks that each matches: the EC key the certificate's public key,
  the ML-DSA key the certificate's `subjectAltPublicKeyInfo`. The ML-KEM key
  is checked against the ML-KEM public key hash recorded in the protected
  shared key's envelope (see Key wrapping). A missing or mismatched key
  raises an error that names the secret. There is no fallback to
  classical-only operation.
- `load(with_private_key=False)` and `from_string` need only the
  certificate. Verification uses the EC public key and the ML-DSA public
  key from `subjectAltPublicKeyInfo`.
- Restoring a secret from backup restores its certificate and key file
  together, and is subject to the same checks.
- `save_tmp_private_key`, which writes an unencrypted key for Angie, writes
  only the EC key. It must never write an ML-DSA or ML-KEM key.
- Every class or tool that writes keys writes the full bundle:
  `Secret.save_private_key`, the `NetworkRootCaSecret.save` override and
  `tools/create_csr.py`. `CertChain.save` writes only certificates and is
  unchanged.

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
The format version is 3 for all of them. ECDSA signs SHA-256 of
`signed_bytes`. ML-DSA signs `signed_bytes` with the purpose as its context
string. A signature made for one purpose or version fails for any other.

API:

- `DataSecret.sign_message(message: bytes, purpose: SignaturePurpose)`
  returns a `HybridSignature` with two fields, `ecdsa: bytes` and
  `mldsa: bytes`.
- `DataSecret.verify_message_signature(message, signature: HybridSignature,
  purpose)` requires both. The secret must be validated (see Where
  certificates enter a process).

On the wire, the two signatures always travel as two separate Base64
fields. Each format below names them.

**Data contracts.** `message` is the schema string, as today.
`MessageSignature.as_dict` returns today's `timestamp` and `certificate`
keys (informational, unchanged) plus:

```json
{
  "format_version": 3,
  "hash_algorithm": "SHA256",
  "signature": "<Base64 ECDSA>",
  "pq_algorithm": "ML-DSA-65",
  "pq_signature": "<Base64 ML-DSA>"
}
```

`MessageSignature.from_dict` (`byoda/util/message_signature.py`) and
`Schema.verify_signature` (`byoda/datamodel/schema.py`) reject a dict
without `format_version` 3 or without either signature. Unknown extra keys
are ignored.

**Claims.** Version 1 concatenates field values without separators
(`Claim._get_bytes`, `byoda/datamodel/claim.py`, around lines 423 to 460),
so different claims can produce the same bytes. Version 3 replaces it:

```text
message = orjson.dumps(
    {
        "claim": {<each field in CLAIM_FORMAT_VERSION[3]
                   ['additional_claim_fields']>: <value>},
        "object": {<each field in object_fields>: data[field]},
    },
    option=orjson.OPT_SORT_KEYS,
)
```

- `additional_claim_fields` for version 3 is version 1's list.
  `signature` and `pq_signature` are never in it.
  `signature_format_version` is set to 3 before the message is built.
- Datetimes are ISO 8601 strings in UTC, UUIDs strings, lists JSON arrays,
  as orjson serializes them. A missing object field raises an error, as
  today.
- The claim stores `signature` (ECDSA, Base64) and `pq_signature` (ML-DSA,
  Base64), with `signature_format_version` 3.

Code to update: `CLAIM_FIELDS` and `CLAIM_FORMAT_VERSION`
(`byoda/datamodel/claim.py`, around lines 48 to 83), `Claim.create_signature`
(which hard-codes version 1, around line 377), `Claim._get_bytes`,
`Claim.verify_signature`, `from_model`, `from_dict`, `as_dict` and
`store_claim`, the `Claim` model in `byoda/models/content_key.py` (around
lines 19 to 102), and `tools/sign_claims.py`. The claim objects in
`tests/collateral/byotube.json` and `tests/collateral/addressbook.json`
gain a required `pq_signature` string. The BYO.Tube contract gets a new
version, signed with the new hybrid network and service data secrets.
Repos that create or store claims through these libraries, such as byomod
and byotube, need the same field.

**Data-proxy requests.** `message` is version 2's canonical JSON envelope
with `signature_format_version` 3:

```text
message = orjson.dumps(
    {
        "signature_format_version": 3,
        "service_id": service_id,
        "relations": relations,
        "timestamp": timestamp,
        "origin_member_id": origin_member_id,
        "filters": filters,
    },
    option=orjson.OPT_SORT_KEYS,
)
```

Nested and logical filters are included as they are in version 2. The ECDSA
signature travels in the existing `origin_signature` field, and the ML-DSA
signature in a new `origin_pq_signature` field.

Code to update: `QueryModel` and `UpdatesModel`
(`byoda/models/data_api_models.py`, around lines 184 to 195) gain
`origin_pq_signature`; `check_signature_format_version` (around line 119)
accepts only 3; `DataProxy._create_plaintext`, `create_signature` and
`verify_signature` (`byoda/datamodel/data_proxy.py`, around lines 429 to
547) support only version 3, with no default; and
`MemberData._get_data_from_pods_recursively`
(`byoda/datamodel/memberdata.py`, around lines 642 to 650) always uses
version 3. A missing version, or version 1 or 2, is rejected everywhere.

Verification rejects a signature that lacks its post-quantum part, whatever
version it claims.

### Encryption at rest

Fernet is replaced by AES-256-GCM. The data key (today's shared key)
becomes 32 random bytes. It is never used directly to encrypt: every file
and message gets its own key derived from it.

Callers pass a `context` string that names what is encrypted, for example
`sqlite-backup:<database name>` or `document:<document name>`. It is a
logical name, not a storage path, so moving a file doesn't break it. A
file or message decrypts only under the context it was encrypted for, so
one valid backup can't be substituted for another.

Messages (`encrypt`/`decrypt`, used by the document store):

```text
salt     = 16 random bytes
msg_key  = HKDF-SHA256(ikm=data_key, salt=salt,
                       info="BYODA-MSG-v1" || 0x00 || context, L=32)
nonce    = 12 random bytes
aad      = u8(1) || salt
output   = u8(1) || salt || nonce || AES-256-GCM(msg_key, nonce, data, aad)
```

Files (`encrypt_file`/`decrypt_file`, used by SQLite and Postgres backups):

```text
header    = "BYODAENC" || u8(1) || file_id         (file_id: 32 random bytes)
file_key  = HKDF-SHA256(ikm=data_key, salt=file_id,
                        info="BYODA-FILE-v1" || 0x00 || context, L=32)
chunk i   = u32le(len(ct)) || ct                    (i = 0, 1, 2, ...)
ct        = AES-256-GCM(file_key, nonce_i, plaintext_i, aad_i)
nonce_i   = u32be(0) || u64be(i)
aad_i     = header || u64be(i) || u8(final)
```

- Chunks hold 65,536 bytes of plaintext, except the last, which may be
  shorter. This also fixes today's `block_size = 1 << 16 - 4`, which is
  4,096 because of operator precedence.
- `final` is 1 on the last chunk and 0 on all others. The writer reads one
  chunk ahead to know which is last.
- An empty file is a single empty chunk with `final` 1.
- On decryption, a chunk length above 65,536 + 16 bytes is rejected before
  anything is read or allocated.
- Decryption rejects: a wrong magic or version; a chunk that fails
  authentication; end of file before a chunk with `final` 1; any data
  after it.
- `decrypt_file` writes to a temporary file and renames it to the target
  only after the final chunk is verified. On any failure the temporary file
  is removed and the target is untouched.
- Because each file has its own key and the header is in every chunk's
  associated data, a chunk can't be moved to another file, reordered,
  dropped or truncated without detection.

### Key wrapping

The data key is wrapped for the secret's own key pair with both algorithms.
`create_shared_key` loses its `target_secret` parameter: wrapping is only
ever for the secret's own keys, whose ML-KEM key is in its own key file.
The test that wraps for another secret (`tests/unit/secret_test.py`, around
lines 702 to 725) is removed.

```text
eph        = new ECDH P-256 key pair
ss_ec      = ECDH(eph.private, own EC public key)              (32 bytes)
(ss_kem, ct_kem) = ML-KEM-768.Encaps(own ML-KEM public key)
                                       (32 bytes, 1,088 bytes)
info       = "BYODA-KEYWRAP-v1" || ct_kem || eph_pub || own_ec_pub
             || own_kem_pub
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
`kem_ciphertext`, `kem_public_key_sha256`, `nonce` and `ciphertext`.
Unwrapping checks that the SHA-256 of its own ML-KEM public key matches,
and rejects any other algorithm, including today's
`ECDH-P256-HKDF-SHA256-AESGCM`.

Test vectors with fixed keys and randomness are committed under
`tests/collateral/`.

Affected callers: SQLite and Postgres backups (`byoda/storage/sqlite.py`,
`byoda/storage/postgres.py`), the document store
(`byoda/datastore/document_store.py`), and the protected shared key of
accounts and members.

### TLS

Angie, on Ubuntu 26.10, has two kinds of server, told apart by the
certificate they present:

- **Mandatory hybrid:** every server that presents a BYODA CA certificate.
  Browsers don't trust BYODA's CAs, so only BYODA's own clients can
  connect. This covers the service server (`svcserver/files/service.conf`,
  `docs/files/angie-service.conf`) and the pod's servers that present a
  BYODA certificate, with or without client-certificate checks
  (`podserver/files/virtualserver.conf.jinja2`). Directives in each such
  `server` block:

  ```nginx
  ssl_protocols  TLSv1.3;
  ssl_ecdh_curve X25519MLKEM768;
  ```

- **Opportunistic hybrid:** every server that presents a Let's Encrypt
  certificate, including `dir.byoda.net`
  (`docs/files/dirserver-angie-virtualserver.conf`, also over QUIC) and the
  pod's custom-domain server. Directives in each such `server` block:

  ```nginx
  ssl_protocols  TLSv1.3 TLSv1.2;
  ssl_ecdh_curve X25519MLKEM768:X25519:secp384r1;
  ```

- The global `ssl_ecdh_curve secp384r1` lines
  (`podserver/files/angie/angie.conf`, line 76; `docs/files/angie.conf`,
  line 37) are removed, so they can't exclude the hybrid group.
- Upstream connections from Angie (`svcserver/files/api.conf` and the
  directory-server proxy in `docs/infrastructure/directoryserver.md`)
  use `proxy_ssl_conf_command Groups X25519MLKEM768` when the upstream is
  a mandatory-hybrid server, and `X25519MLKEM768:X25519:secp384r1`
  otherwise.
- `ssl_verify_depth` and `proxy_ssl_verify_depth` are set to 3 everywhere
  (the number of intermediate CAs allowed), replacing today's mix of 2, 4
  and 5.
- Access logs include `$ssl_curve`, so the negotiated group can be checked
  in production.

`Dockerfile-angie` moves to `FROM ubuntu:26.10`.

Python clients (`ApiClient`, the websocket clients, `updates_listener`)
offer X25519MLKEM768 first through OpenSSL 3.5's defaults. When the Python
version provides a way to set the client group list, set it explicitly.

## Testing

Unit tests, under `tests/unit`:

- Root CA pinning: a matching root is accepted; a valid, independently
  generated hybrid root is rejected through `load`, `from_string` and
  `save`, whether downloaded or found in local storage, and is not saved;
  `create_network.py` refuses to create a root without `--new-root`.
- Hybrid certificate issue and validation, root to data certificate, for
  every profile.
- Path rejection cases: a tampered ECDSA signature; a tampered ML-DSA
  signature; a valid ML-DSA path with an invalid ECDSA path, and the
  reverse; each of the three extensions removed; an extension copied from
  another certificate; a duplicate extension; an unknown critical
  extension; an ML-DSA key of the wrong parameter set; mismatched issuer
  name or key identifier; an expired intermediate; a violated path-length
  or CA constraint; more than 3 intermediates.
- Profile and issuer selection: a TLS leaf presented where a data leaf is
  expected, and the reverse; a data leaf without extensions; a certificate
  with the expected common name issued by another service's CA.
- Entry points: each listed entry point rejects a valid hybrid certificate
  of another member, service, app or purpose, and doesn't cache it; an
  unvalidated secret can't verify signatures or wrap keys.
- Cache: a hit for another identity misses; an expired entry is
  revalidated.
- Independent encodings: the Bouncy Castle vectors verify; certificates
  and CSRs produced by BYODA verify in Bouncy Castle (this may run as an
  integration test if it needs a JVM).
- CSRs: no alternative key; a bad alternative signature; extensions on a
  TLS CSR; `sign_csr` with `expire` still reviews; path length on issued
  CA certificates; an authenticated member requesting another member's
  UUID or service ID; an authenticated app data renewal, and one for
  another app ID.
- Data signatures: round trip for each purpose; rejection when either
  signature is missing or tampered; a signature replayed under another
  purpose or version; data-proxy format versions none, 1 and 2; claim
  version 1; contract dicts without `format_version` 3.
- Messages: round trip; tampering; the wrong version; the wrong context.
- Files: round trip; a chunk swapped in from another file encrypted with
  the same data key; a whole file decrypted under another context;
  reordered, dropped and truncated chunks; an empty file; a file that is an
  exact multiple of the chunk size; data after the final chunk; an
  oversized chunk length; no output left behind after a failure.
- Key wrapping: the test vectors; tampering of each envelope field; the old
  algorithm rejected; a mismatched ML-KEM key.
- Private keys: a key file missing a key; mismatched key pairs; a
  certificate-only load needing no key file; `save_tmp_private_key` writes
  only the EC key; the root CA save keeps its ML-DSA key.

Integration tests, under `tests/integration`:

- For every internal connection type (pod to pod, pod to service server,
  pod to directory, service server to directory, Angie to upstream), the
  negotiated group is X25519MLKEM768. A client offering only classical
  groups is rejected by every mandatory-hybrid server.
- The scale-budget benchmark.
- The existing functional flow (create network, register service, create
  account and member, sign data contract) passes with hybrid secrets.

## Left to the builder

- The ASN.1 library for `PreTbsCertificate` handling, Python or Rust.
- The size of the validated-certificate cache.
- How to structure the code beyond the names this document fixes
  (`CertValidator`, `HybridSignature`, `SignaturePurpose`).
- Whether `cryptography`'s path validator, with its extension policies, can
  serve the ECDSA path, or a path walk of its own is needed.
- Further certificate entry points found while implementing.

## Follow-ups

- When Let's Encrypt issues post-quantum certificates, configure Angie with
  both a classical and a post-quantum Let's Encrypt certificate on browser
  endpoints.
- Hybrid TLS authentication, when a TLS stack supports hybrid certificates.
- Authorizing replacement data certificates with the existing hybrid data
  key.
- JWTs.
- The next Angie base image, before Ubuntu 26.10 support ends.
