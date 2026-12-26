# PR #196 corrections: engineering and verification report

Branch: `arena/84dcde06-nilive-bot`. Base head: `e1127cd`. New commit: `ae254c353ffa63b77c9a1c79fe8cda742efeaeec`.
**Not pushed:** no GitHub credentials were available. The remote branch is still at `e1127cd`.

Apply on the PR branch: `git am patch/*.patch && git push origin HEAD:arena/84dcde06-nilive-bot`
(`git am` keeps the message but produces a different commit SHA.)

## Resolved
| Finding | Fix |
|---|---|
| H1 double dispatch | The return card is sent with only `AFKMentionsDynamicButton`; custom ID unchanged |
| H2 footer icon | Footer text and http(s)/attachment URL required in composer, send and template save; `embedFromApi` no longer treats an object as text |
| `/embed_send` | Reads the footer object and integer colors; refuses bad footers with a message |
| Minigames | Field kept and supported: text and icon rendered; attachment:// refused |
| Concurrent edit alerts | Alert only when the mention row is newly inserted |
| Uncached member leave | `on_raw_member_remove` |
| Stale comments | Updated |

## Changes beyond the review findings
- `/embed_send` also sent composer `author`, `image` and `thumbnail` objects as literal text. Fixed, since sending saved templates still failed otherwise.
- Minigames crashed on a composer `author` object (`discord.InvalidArgument` does not exist). Fixed by the same flattening; the dead `except` clauses remain.
- The shared footer rule (also used by Shop Publisher) now rejects non-text footer text and whitespace-only text with an icon.

## Deferred
- Edits of uncached messages: there is no "before" state to find new mentions.
- Departures while the bot is offline: needs startup reconciliation.
- Re-adding a mention on the same message in a later session: needs a change to the UNIQUE key (schema).
- Leading spaces before a reason are stripped by discord.py: changing it alters parsing. Product decision.
- Failed DM leaves the original message: deleting it would remove the text with no explanation delivered. Kept as is.

## Tests executed
| Check | Result |
|---|---|
| `scripts/test_afk.py` (real discord.py 2.7.1 ViewStore) | 207/207 |
| Command-gating, alias, command suites | same results as main |
| `scripts/test_embed_footer_icon.js` | 8/8 |
| `tests/test_embed_footer_paths.py` (save, send, `/embed_send`, minigames) | 9 passed |
| Composer, attachment, JSON bridge, minigame, publisher scripts | same results as main |
| `git diff --check`, py_compile, `node --check`, template script syntax | pass |

Head was compared with `main` (31f5224). Differences: the new/expanded tests only.
The full comparison ran before a final comment-only reflow in `cogs/afk.py`; `test_afk.py` was rerun after it.

Baseline failures, identical on main: 7 pytest tests in 4 files; `test_afk_dashboard.py` (ValueError);
`test_command_shared_editor.js` and `test_moderation_smooth_navigation.js`.

Reproduction: the new Python and JS footer tests failed before the fix. Reintroducing the old send line
gives 2 handlers per click; removing `new_only` gives 2 alerts and fails the AFK suite.

## Remaining risks
- No live Discord or real-browser test. The new send/save/minigame toasts are only syntax-checked.
- URL validation follows the repository's lenient rule, so some bad URLs (e.g. a space in the host) still pass.
- Stored templates with an icon-only footer are now refused until edited.
- The legacy `/api/save-embed-template` route is not validated; `/embed_send` checks its rows when sending.
- `attachment://` references other than footer icons in saved templates still cannot resolve in `/embed_send`.
