# Decisions required

## Infinity Aura — unresolved and out of scope for this remediation pass

Owner decision (2026-12-13): skip Infinity Aura and document it as unresolved; do not invent behavior, add placeholder code, or block Rank/Role and MVP work. The previously supplied `nilive-remediation.zip` was checked and contains no Infinity Aura specification or implementation. Searches of the repository and GitHub state also found no definition in the available code, docs, history, PRs, issues, or branches.

The following rules are currently undefined and require an owner-approved specification before implementation or verification:

- qualification;
- ownership and persistence;
- grant conditions;
- retention conditions;
- removal conditions;
- recovery and restart behavior.

Infinity Aura has **not** been implemented or verified. This is a separate owner decision and does not block the remaining Rank/Role and MVP remediation.

## Explicit clearing of MVP setup fields

No intentional clear operation for the `/mvp_setup` role or announcement-channel options is currently exposed: Discord's optional role/channel parameters arrive as `None` both when omitted and when cleared. The approved partial-update correction treats `None` as omission, preserving stored values. If administrators need to clear either setting, an explicit clear option/command should be designed and approved separately; omission must not be overloaded as a clear action.
