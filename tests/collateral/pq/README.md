# Post-quantum test collateral

## Legacy Fernet file fixture

`legacy-fernet-file.bin` was generated before `DataSecret` switched from
Fernet to AES-256-GCM, from the base commit
`cd7f6b243910d41797aac1d524cf5b2ca9104b74`, using the then-current
`DataSecret.encrypt_file`.

Method:

- Input: 12,000 deterministic bytes, `bytes(i % 256 for i in range(12_000))`.
- Chunk size: the old `encrypt_file` default `1 << 16 - 4`, which Python
  evaluates as `1 << (16 - 4)` = 4,096 bytes, giving three chunks of
  4,096, 4,096 and 3,808 bytes.
- Keys: a throwaway `Fernet.generate_key()` was generated in memory for
  the run and was not written to the repository.
- Output format: for each chunk, `u32le(len(token)) || Fernet token`.
- Size: 16,308 bytes (SHA-256
  `30bfe6f7439852517bfe739b33b3ae142d0de9d26f4163d35d81dc9cb070dc2a`).

Script outline (run before changing `byoda/secrets/data_secret.py`):

```python
from cryptography.fernet import Fernet
from byoda.secrets.data_secret import DataSecret
import os, tempfile

data = bytes(i % 256 for i in range(12_000))
key = Fernet.generate_key()
secret = DataSecret()
secret.shared_key = key
secret.fernet = Fernet(key)
with tempfile.TemporaryDirectory() as d:
    src = os.path.join(d, 'input.bin')
    out = os.path.join(d, 'out.bin')
    with open(src, 'wb') as f:
        f.write(data)
    secret.encrypt_file(src, out)
    with open(out, 'rb') as f:
        blob = f.read()
with open('tests/collateral/pq/legacy-fernet-file.bin', 'wb') as f:
    f.write(blob)
```
