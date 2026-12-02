# Decisions

Short records of the choices behind the CAM Kit. Each file states the context, the decision, the
consequences and a status.

| Status             | Meaning                                                           |
| ------------------ | ----------------------------------------------------------------- |
| Accepted           | Decided and implemented. Evidence is in the file.                 |
| Accepted (interim) | Implemented as a workaround until the Engine provides the fields. |
| Proposed           | Agreed direction, not built. Nothing in the code depends on it.   |

| #                                                        | Decision                                                           | Status             |
| -------------------------------------------------------- | ------------------------------------------------------------------ | ------------------ |
| [0001](0001-external-python-and-loopback-addin.md)       | External Python and a local add-in over loopback; no MCP setup     | Accepted           |
| [0002](0002-pinned-fusion-essentials-host.md)            | Reuse pinned Fusion-Essentials host handlers, assembled at build   | Accepted           |
| [0003](0003-per-user-install.md)                         | Per-user install with a private uv and Python and a prebuilt wheel | Accepted           |
| [0004](0004-workspace-per-design.md)                     | One workspace per saved design, keyed by DataFile id               | Accepted           |
| [0005](0005-geometry-binding-with-evidence.md)           | Geometry-based binding with evidence, and its limits               | Accepted           |
| [0006](0006-receipts-idempotency-ownership.md)           | Receipts, idempotency and ownership for metered and native writes  | Accepted           |
| [0007](0007-skills-as-agent-interface.md)                | Skills as the agent interface                                      | Accepted           |
| [0008](0008-cam-export-and-translation-port.md)          | Use the CAM export artifact and port an existing translation       | Accepted           |
| [0009](0009-forward-reverse-maps-and-engine-requests.md) | Forward and reverse maps, and Engine change requests               | Accepted (interim) |
| [0010](0010-local-engine-stack.md)                       | A local Engine stack for API iteration                             | Accepted           |
| [0011](0011-broad-native-apply.md)                       | Build every CAM-export pass natively, keyed by pass                | Accepted           |
| [0012](0012-flexible-fusion-python.md)                   | Flexible Fusion Python with guardrails (`kit_python`)              | Accepted           |
| [0013](0013-merge-with-vibe-kit.md)                      | Merge with vibe-kit: which side won per area                       | Accepted           |
| [0014](0014-two-installs.md)                             | Two installs, Claude Code plugin and Fusion folder, each complete  | Accepted           |

Related: [architecture](../architecture.md), [mapping](../mapping.md).
