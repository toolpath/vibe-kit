# 0006. Receipts, idempotency and ownership for metered and native writes

Status: Accepted. Amended by [0011](0011-broad-native-apply.md): the last part of a native edit's
identity is the export pass key, and the action id is a mutable attribute of the record.

## Context

Analyses and plans are metered. A lost connection must not pay twice. Fusion writes are not
transactional, a process can die between creating an operation and marking it, and a copied design
carries another workspace's markers. The kit must never delete customer content to undo a failure.

## Decision

Engine side:

- Each metered unit of work is a receipt, keyed by a fingerprint of the tenant (origin, org, key
  id), the source digest, the operation and the canonical request (method, path, query, body).
- The idempotency key and the exact request body are committed to SQLite before any request is
  sent. A replay uses the same key. Other callers attach to the same receipt.
- Receipt states: `pending`, `queued`, `succeeded`, `failed`, `indeterminate`. A definite failure
  stays failed until an explicit `refresh=True`.
- A 4xx refusal at dispatch (other than 429) starts a new key, because no job exists. Any other
  failure keeps the key and replays it. 429 and 503 retry up to three attempts and honor
  `Retry-After` up to 60 s.
- A lost wait reattaches to the recorded job (reconnect: give up after 120 s).
- `Workspace.active(reuse_only=True)` refuses any call that would spend (`would_spend`).
- Receipts hold no keys, presigned URLs, CAD or library contents.

Fusion side:

- Every native edit has a logical identity (workspace, capture target, plan, setup index, action),
  unique in SQLite, plus a per-dispatch mutation UUID. The record is `pending` before anything is
  sent.
- The operation's native id is recorded at once. Then the kit stamps the attributes
  `toolpath.camkit/{workspace_id, logical_id, mutation_id}`, then configures and reads back.
- A rerun creates nothing (`already_applied`). A hand edit is kept and reported (`conflict`).
  A different plan on an owned setup needs `on_existing="additional_setup"`.
- After a timeout or crash, `reconcile` resolves from native evidence (`resume`, `not_executed`,
  `candidates`, `conflict`, `stale_document`). An unmarked candidate is adopted or released only by
  explicit call. It never triggers a blind retry.

## Consequences

- Deviation from the plan: ownership is stamped right after creation, before faces and parameters,
  to shorten the unmarked window. The plan marked last. A crash between creation and stamping still
  leaves an unmarked operation. It surfaces as a candidate.
- No host tool deletes anything, so an operation that must be recreated is released in the record
  only after it is verifiably gone (`release_missing`).
- Copied operations are ignored for ownership and warned about.
- Acceptance found that a rerun regenerates `already_applied` operations whenever another
  operation in the run is new. It is not fixed.
