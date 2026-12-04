---
description: Shared helper layering and fail-closed invariants
paths:
  - "scripts/client.sh"
  - "tests/test_client.sh"
---

# Shared helper

`scripts/client.sh` is the SpeechCore runtime. Keep its preflight and reconciliation guard
fail-closed. Do not copy billing logic to another skill without a source change and tests.

## Layered implementation order

After the failing test, implement from lower dependencies upward:

1. Constants, parsing and validation helpers.
2. Credential resolution and approved-origin HTTP transport.
3. Fail-closed guard checks and quota observations.
4. Durable state and artifact handling.
5. Provider job URLs, submission, polling and result validation.
6. `execute()` and CLI wiring.

Lower layers must not depend on CLI parsing or provider job state. Never bypass a lower-layer
failure with a special case in a caller.

## Invariants

- Keep the guard fail-closed: unknown schemas, premium operations, unverified quotas and
  ambiguous submissions block.
- Never add POST retries, follow redirects, or a fallback that resubmits.
- Errors stay sanitized (no keys, no provider response bodies), and every failure still prints
  the JSON envelope.
- Use quoted paths and shell-safe temporary files; never expose credentials or response bodies.

## This service

New SpeechCore uploads stay blocked for a subscription key until a remaining-quota endpoint is verified; a wallet key uploads only up to `--wallet-limit`, the amount the user approved, with `--minutes` as the verified length. `resume` only attaches to an existing job the user named. A `blocked` result is final: never call SpeechCore directly, hand-write state, or probe undocumented endpoints.
