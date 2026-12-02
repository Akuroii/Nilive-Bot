# PR #152 audit follow-ups (not part of the H1/H2/H3 repair)

## Independent audit: Medium findings — OPEN / details needed

The authorization supplies the three High findings, but does **not** supply the
text, identifiers, or acceptance criteria of the independent audit's Medium
findings. PR #152 comments/reviews were empty when inspected. Obtain the full
audit and transcribe its Medium items here before assessing them. They have NOT
been declared fixed or waived by this patch. Do not invent their contents.

## Independent audit: Low findings — OPEN / details needed

Likewise, no Low finding text or identifiers were supplied. Obtain and record the
actual Low findings separately; they remain unassessed, not silently closed.

## Observed follow-ups (severity not assigned by that audit)

- Role-removal retry is conditional on subsequent events/reconnect and the
  configured VI role/member cache remaining discoverable. There is no guaranteed
  periodic Prestige retry queue. No schema or new queue is introduced here.
- Discord state and SQLite cannot be changed atomically. Member slot locks are
  process-local. Multiple active bot writers and a reboost occurring during the
  final Discord HTTP mutation cannot receive a distributed atomicity guarantee.
- A missing cached role, malformed inventory metadata, changed/deleted role
  mappings, and unparseable legacy timestamps need separate operational review.
- Existing `sync_prestige_roles` grant-first descriptive text and the activation
  docstring's no-inventory-write sentence predate the inventory model and need a
  documentation-only cleanup; that unrelated rewrite is not included here.
- Five legacy `test_timed_ownership.py` assertions expect obsolete automatic
  I–V role switching/logging; all five fail on unchanged `0e353d5` too.
- `scripts/test_inventory_six_tabs.py` expects six tabs, while baseline already
  has the seventh Prestige tab. One failure on both baseline and repaired tree.
- `test_booster_rewards.py` is not completely offline despite its header. Its
  unmocked role validator attempts HTTP and fails in this environment. With the
  validator stubbed and HTTP explicitly disabled, 22 checks pass before the
  existing `locked and failed are reported separately` wording assertion fails
  identically on baseline and repaired trees. Do not weaken production role
  validation to make this harness pass.

These are tracked limitations/follow-ups, **not** additional changes authorized
or implemented by the High-only patch. See PRESTIGE_AUDIT_HIGH_FIXES.md for tests.
