# Phase 4: offline sample and deliverable handoff

The mock LIMS operations are local-only and muted, enabled by `ngs_enable_mock_lims`. They exchange metadata and generate an explicit placeholder text file; there is no external HTTP client, real result upload, live LIMS, or mail transport. The existing shipment simulation gate still governs returns.

- Use the persisted intake sample key, not a customer label or document name. The manifest links the order/service, project, receipt and published QC by that key. Same labels on different projects remain different identities. Legacy samples with missing identity or order links do not become deliverables by inference.
- Staff release a placeholder only after a selected QC record is published, passes, and belongs to the same sample and order. The release reference is idempotent for the same evidence. The portal lists release links separately from QC results, and the download checks customer, current links, the exact private attachment, and its SHA-256. A native file link is not a portal download grant.
- New returns retain stable keys. A historical return with only mutable names is not attributed to a stable sample automatically. A staff user can explicitly confirm its current samples through `confirm_legacy_return_samples`, with an audit reason, before dispatch. Already dispatched legacy records keep their shipment-level history. Only actual simulated dispatch adds authorized fees.

Real LIMS and real buyer/partner endpoints remain approval-gated. The mock run does not certify external identity mappings, real storage or the client's final acceptance.
