---
type: decision
status: active
tags: [backend, caching, redis]
privacy: public
created: 2026-02-14
updated: 2026-03-01
---
# Cache Layer Decision

Use a two-tier cache with in-process LRU for hot lookups and Redis for shared session state.

## Rationale

- Reduces database read load during traffic spikes.
- Keeps invalidation explicit via versioned cache keys.

## Log

- 2026-02-14: Initial proposal accepted by backend team.
- 2026-03-01: Confirmed TTL policy of 15 minutes for session entries.
