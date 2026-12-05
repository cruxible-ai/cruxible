# Governance and review

Ceremony scales with what a change can widen:

- **Cold, always reviewed:** trust boundaries (independent approval setup,
  provider installs and publishes, vocabulary changes, and settle grants beyond
  observations).
- **Warm, one grant or approval:** routine automation (one bounded observation
  settle grant per Line, approving a pure provider update that does not widen
  operations, and enabling scheduled runs).
- **Hot, ordinary writes:** daily judgment under the instance's policy through
  the typed Python SDK (`cruxible python`, `.cruxible/schema.py`) and
  `.cruxible/floor/`. Pin judgments to the upstream Claims they rest on and
  check dependents and blast radius before revising foundational Claims.

Never approve your own proposal, including when daemon auth is off or local
policy allows self-approval. A second agent acting as an independent `reviewer`
principal reviews the exact candidate (value changes, citations, definitions,
blast radius, and candidate digest) and signs that reviewed digest. With no
second principal, set one up rather than self-approve. The person approves only
if they asked to.

A proposal is not accepted state. Verify the acceptance receipt's coordinate
before reporting a change as accepted. A changed or stale candidate needs fresh
review; only its author readmits a stale proposal, and old approvals never
transfer. Report a pending proposal or refusal with its served repair rather
than retrying blindly.

For teams, use authenticated credentials and separate principals (author,
reviewer, operator) with keys and tokens outside the plugin. Host
initialization, credential provisioning, and approval-policy changes are
separately authorized operator work.
