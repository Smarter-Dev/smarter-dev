# Virtual files v1

Deploy migration `8cb349f007d2` and the web API before the worker.
Use the bot API key and POST JSON to
`/api/proactive-files/v1/guilds/{guild_id}/{operation}`.
Use a decimal Discord guild ID. Keep paths and file data out of URLs and logs.
An old web server may return a route 404. Treat that as unavailable and continue
the wake. Check the current state before retrying an unconfirmed mutation.

## Operations

All successes return HTTP 200. Mutations return `{"ok":true}`.

| Operation | JSON body | Result |
| --- | --- | --- |
| `list` | `{}` or `{"directory":"projects"}` | `entries` in name order, one level deep. Each entry has `name` and boolean `directory`. Files add visible character count `size` and ISO 8601 `updated_at`. An absent directory returns an empty list. |
| `open` | `{"path":"projects/jam.md","start_line":1,"limit":100}` | `content` with original line endings and `next_line` (null at EOF). Optional 1-based start and 1–200 lines per page, defaulting to the values shown. |
| `create` | `{"path":"projects/jam.md","content":"Demo lasts 90 seconds."}` | Create at an unused path. |
| `edit` | `{"path":"projects/jam.md","old_text":"90","new_text":"120","replace_all":false}` | Exact, case-sensitive, non-overlapping replacement. Require one occurrence of nonempty old text unless replacing all. Empty new text removes the match. |
| `rename` | `{"path":"projects","new_path":"archive/jams"}` | Move a file or entire directory in one transaction. No merging, overwriting or moving into itself. |
| `delete` | `{"path":"archive/jams/jam.md"}` | Remove one complete file. A directory cannot be deleted directly. |

Paths use Unicode NFC, are case sensitive and relative, and contain at most
200 characters. Slash separates components. Empty, whitespace-only, dot and
dot-dot components and control characters are invalid. Paths also exclude
Unicode line and paragraph separators (Zl and Zp) and bidirectional controls
(U+061C, U+200E–U+200F, U+202A–U+202E and U+2066–U+2069). Emoji sequences
with a zero-width joiner (U+200D) remain valid. Only list accepts an
optional trailing slash. Directories exist exactly while a file has that prefix.
A path cannot be both a file and directory. The guild memory transaction lock
serializes writes against current rows, including purge and retag. A file starts
at revision 1. Each edit or move advances its revision and update time.
Every file counts toward the 200 per guild. Contents may have up to 20,000
characters including line endings. PostgreSQL text excludes NUL.
An oversized edit returns HTTP 400 with the same message for every file,
`That change can't be saved because the file would be too large. Use another file.`

## Visibility and refusals

A guild memory pause withholds all operations. The memory opt-out gate checks
paths and text on the server. List, size and pagination use visible entries
and lines only. Edit matches within contiguous visible runs. It checks the
rebuilt text and preserves every filtered line byte for byte. Delete removes
the entire visible file. Moving a directory also moves its filtered descendants
without disclosing names or counts.

Validation errors use HTTP 400 or 422. Domain errors carry a safe `detail`
string. A privacy refusal returns 403. Missing files and direct requests for
hidden files both return 404 with `No such file.`. Unavailable destinations,
the guild cap and match conflicts return 409. A missing match returns
`No match for old_text.` and ambiguous text returns
`Multiple matches. Specify more text or set replace_all.`. A failure changes
nothing unless the commit outcome is unknown (503 or transport failure).
File contents are read on demand and kept out of later wakes' tool history.
