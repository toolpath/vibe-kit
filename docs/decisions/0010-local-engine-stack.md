# 0010. A local Engine stack for API iteration

Status: Accepted

## Context

The requests in [0009](0009-forward-reverse-maps-and-engine-requests.md) touch the kernel, the
Engine service, the OpenAPI contract and the generated SDK. The production Engine is metered, and
the kit is pinned to a released SDK (0.26.0) and a read of OpenAPI 1.49.0. A contract change cannot
be tried end to end against production.

## Decision

- Run a local Engine (kernel, API and worker) from local source checkouts when prototyping a field.
- Point the kit at it with `TOOLPATH_API_URL` or `Engine.open(base_url=...)`. The default stays
  the production API, and `camkit doctor` shows the origin in use.
- Changes stay local until reviewed in the Engine's own repositories.
- The kit never depends on an unreleased field. A field becomes usable only after the contract is
  released and the SDK pin is raised.

## Consequences

- Needs the Engine's source repositories, which are not part of this repository.
- Observed: an analysis of the fixture plate on a local stack (API 1.49.0, kernel 0.36.0) matched
  production (same features, regions and `preparationId`).
- No Engine contract change has been tried end to end through it yet.
- A local contract can drift from the pinned SDK. The kit's decode checks report an unreadable
  field as `incompatible_payload`.
