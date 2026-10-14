# Rust Merkle trees

`byoda.util.merkletree.ByoMerkleTree` wraps the PyO3 extension in
`native/byoda_native`. Rust owns node storage, incremental tree updates,
entry hashing, prefix/range roots, inclusion and consistency paths, lookup,
and directory ingestion. Python retains the public adapter, `pymerkle`
proof objects and verification interoperability, node display, and JSON
persistence. There is no Python fallback if the extension is unavailable.

Existing callers, including YouTube asset ingestion, need no changes.
The default remains SHA-256, 1 MiB blocks, sorted filenames, and exclusion
of `merkle-tree.json`. Empty files produce no leaves. Security prefixes
remain `0x00` for leaves and `0x01` for branches; the empty-tree hash has
no prefix. All eight SHA-2/SHA-3 algorithms supported by pymerkle are
implemented. The saved `leaf_digests` JSON format is unchanged; as before,
that format does not record algorithm or security options.

Tree nodes exposed through `root`, `leaves`, and `find()` are stable,
read-only views of Rust-owned nodes. Standalone Python `Node` objects are
still available for display compatibility. Mutating tree-owned nodes or
replacing the leaves list is no longer supported.

Two existing edge cases are corrected: `init_from_entries` passes the
algorithm by keyword, and `find` uses the tree's configured algorithm and
security mode. Invalid prefix sizes and nonpositive block sizes raise
`ValueError` rather than incidental indexing errors or empty output.

## Development

Install a Rust toolchain (Cargo) and the project's Python 3.14 interpreter.
From the repository root, `uv sync` builds and installs the local extension
using its maturin build backend. Cargo.lock and uv.lock pin dependencies.
Build isolation downloads maturin, and Cargo downloads Rust dependencies
on the first build.

For iterative Rust development in the project environment:

```bash
source .venv/bin/activate
uv pip install maturin
maturin develop --release --locked \
    --manifest-path native/byoda_native/Cargo.toml
```

Re-run the build after Rust source changes. Use release builds for
performance measurements. Native work detaches from Python during file
reading, hashing, tree updates, and proof-path computation. These calls
are synchronous; callers must offload substantial work to a worker
thread when running in an async event loop.

## Verification

```bash
uv run --no-sync python -m unittest \
    tests.unit.merkle_native_test tests.unit.merkle_test
cargo fmt --check --manifest-path native/byoda_native/Cargo.toml
cargo clippy --locked --manifest-path native/byoda_native/Cargo.toml \
    -- -D warnings
```

The self-contained native tests compare every inclusion challenge and
consistency pair for trees up to 33 leaves with pymerkle, across all eight
algorithms and both security settings. The original asset test also
checks the historical root hash and requires the local video collateral.

## Deployment

The Python Dockerfiles build a CPython 3.14 wheel in a separate builder
stage and install it into the runtime virtual environment. The runtime
contains no Rust toolchain. Wheels are built for the image's architecture
and Linux base; they are not intended as portable manylinux releases.

```bash
docker build --target native-builder -f Dockerfile-pod .
```
