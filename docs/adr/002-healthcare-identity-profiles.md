# ADR-002: Healthcare-focused multi-field identity resolution

## Decision
Option C (multi-field scoring) implemented as a fixed scoring engine + healthcare
profiles (`provider-clinical`, `provider-revenue-cycle`, `payer-claims`) + role-labelled
document extractor adapters.

## Safety invariants enforced in code (not config)
- Minimum 2 agreeing fields (integer, no float/bool bypass)
- Auto-link threshold floor (`>= 0.85`), `review_threshold <= auto_link_threshold`, `runner_up_margin >= 0.03`
- Strict non-empty scope equality for strong identifiers (`provider.mrn`, `lab.patient`, `provider.billing_account`, `payer.member`)
- Conflict blocking (conflicting DOB or same-namespace/same-scope strong IDs)
- `REVIEW` / `PENDING_HITL` never returns a confirmed `master_id` or `rag_eligible=true`
- Explicit `ValueError` checks (never `assert`, which `-O` strips)
- Format validation (`validate_identity`) and per-field OCR confidence capping (`confidence_cap`) wired into `IdentityService`
- Decision evidence records profile name, version, hash, field scores, conflicts, and runner-up margin
