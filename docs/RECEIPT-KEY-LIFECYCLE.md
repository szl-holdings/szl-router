# Receipt signing-key lifecycle

Doctrine: keys are environment-only, receipts are honest when unsigned, and rotation retires rather than erases history. Signing remains optional and lazy; routing must continue if key lifecycle setup fails.

## Arming

`SZL_RECEIPT_KEY_PEM` takes precedence over `SZL_RECEIPT_KEY_FILE`. The file form supports rotation: after replacing the PEM atomically, the next receipt notices the file mtime change, or SIGHUP requests an immediate re-read. File reads and key validation are fail-closed: an invalid replacement is rejected and the previous validated key remains active. Never log private PEM.

With neither source configured, an ephemeral session key is generated unless `SZL_RECEIPT_EPHEMERAL=0`; it is explicitly session-scoped. With signing disabled, no signature or key identifier is fabricated.

## Envelope identity and discovery

Every envelope has top-level `key_id`, `alg`, and `created_at`. `key_id` is `sha256:` plus the hex SHA-256 digest of the canonical public SubjectPublicKeyInfo PEM; it identifies a verification key, not a secret. `alg` is `ECDSA_P256_SHA256` for signed envelopes and `UNSIGNED` otherwise. `created_at` is an RFC3339 UTC timestamp with second precision. The signature payload remains the existing library payload: these metadata fields are not silently represented as DSSE-signed claims. Verification must still use the library's original envelope verification contract.

`GET /v1/receipts/keys` returns public keys only: `{keys:[{key_id,public_key_pem,alg,status,created_at,retired_at}],active_key_id,ephemeral}`. Status is `active` or `retired`. The current process retains retired public keys for its lifetime; restart discovery is not an archive. Existing `/v1/receipt/pubkey` remains unchanged.

## Rotation and revocation

Generate a new P-256 key outside the repository. For file-backed keys, write and permission a new file, atomically rename it over `SZL_RECEIPT_KEY_FILE`, then send SIGHUP or allow mtime detection. Fetch `/v1/receipts/keys`, confirm the new active ID and that the old ID is retired, and verify a new receipt against the new public key. Keep the old public key in any external verifier archive needed for historical receipts. PEM-inline rotation requires a controlled process restart; the old in-memory key cannot survive that restart.

Revoke by removing the compromised credential from its source and rotating immediately. To stop signing entirely, remove both key sources and restart with `SZL_RECEIPT_EPHEMERAL=0`; do not claim that in-memory retirement destroys copies of a compromised private key. Publish the affected `key_id`, interval, and successor through the deployment's authenticated operational channel. Discovery is public-key distribution, not proof that a key is trustworthy: pin trusted public keys or authenticate that channel independently.

## Unsigned audit

`GET /v1/receipts/audit` exposes process-local counters and the ephemeral public key when applicable: `{session_id,unsigned_total,unsigned_by_reason,signed_total,active_key_id,ephemeral_public_key_pem}`. Reasons are `library_absent`, `keyless_disabled`, and `signing_error`; signed and unsigned totals count only attempted receipt construction after the library is loaded. `library_absent` cannot be observed by receipt construction because no envelope is produced, so operators must audit startup logs and deployment health for that condition. Counters reset on restart, are not durable or signed, and must not be presented as a complete historical audit. Persist these snapshots and public-key sets externally if audit across restarts is required.
