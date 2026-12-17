# CodeFlow diagnostics

CodeFlow reports failures in the Queue status, a dialog, the application log,
and (for VS Code communication) a session-specific bridge log. The logs record
paths and error details; mismatch diagnostics can include short source and
destination excerpts. Review and redact them before sharing outside your PC.

## Log locations

- Main application: `logs/codeflow.log`
- Rotated main logs: `logs/codeflow.log.1` through `logs/codeflow.log.3`
- VS Code companion bridge: `config/typing_workspaces/codeflow-typing-<session>-<id>.bridge.log`
- Session/file status, attempts, and last verified character: the local SQLite
  database at `database/codeflow.sqlite3` (inspect through Session History).

The bridge log path is included in the main log when a companion connection
fails. Each bridge log belongs to one typing workspace/session. The extension
logs connection attempts, authentication, editor-state request IDs, active file
paths, and document character counts; it does not log the document text.

## Interpreting the typing pipeline

These stages are different and should not be treated as proof of one another:

1. **Input submitted**: CodeFlow called `SendInput`. Windows can accept the API
   request without the intended editor receiving the event.
2. **Document verified**: the companion extension reported the expected active
   file, exact in-memory text prefix, and caret offset after the event.
3. **Checkpoint saved**: CodeFlow sent Ctrl+S and the destination bytes decoded
   to the exact expected checkpoint text.
4. **File completed**: the final saved destination matched the full source text
   under CodeFlow's supported encoding and line-ending rules.

The `Typing started` line includes the total source character count and resume
index. The `Keyboard input submitted through character N` line records an API
submission. `VS Code document confirmed through character N` means the bridge
confirmed insertion. `Verified typing checkpoint` means both editor and disk
content were checked and the checkpoint was saved to SQLite.

## Common failures

### Focus lost

The foreground window no longer matches the bound VS Code destination window.
The engine stops before sending the next character. If CodeFlow was deliberately
shown, use Resume and let the destination VS Code window return to foreground.

### `VS Code document diverged while typing`

The companion reported a different document than the expected source prefix.
The error includes the first differing character offset and text lengths. A
longer destination can indicate editor auto-insertion (for example a language
extension closing a PHP short echo tag); a shorter or differing destination can
indicate dropped input, focus in another editor control, or an editor
transformation. Inspect the nearby source and destination text in the dialog,
then check the matching bridge and main logs. Do not continue from an
unverified position.

### `did not receive the submitted keyboard character`

The bridge did not observe the expected in-memory prefix and caret before its
verification deadline. Inspect the latest bridge request/response lines and
main-log focus state. This does not prove Windows rejected the event; it means
CodeFlow could not confirm editor receipt.

### Saved contents do not match the source

The editor typing loop ended, but disk content differed from the expected
checkpoint or final source. Check whether the bridge had confirmed the same
prefix, whether VS Code saved to the requested path, and whether line endings
were LF or CRLF as detected during scan. The failed destination is left for
inspection.

### Companion extension did not connect

Check that VS Code launched with the `vscode_extension` development path and the
same session's `CODEFLOW_BRIDGE_PORT` and token. The per-session bridge log
shows extension activation, socket connection, authentication, and request
errors. CodeFlow fails closed and sends no typing input until the bridge is
authenticated.

## Safe diagnostic collection

1. Stop the session and note the session ID and relative file path.
2. Copy the relevant timestamped lines from `logs/codeflow.log` and the matching
   `.bridge.log`.
3. Redact usernames, local folder names, repository paths, and any source text
   included in a mismatch excerpt before sharing.
4. Include the CodeFlow commit, Windows version, VS Code version, installed PHP
   extension/Intelephense version, typing mode, WPM, and whether the failure
   happened before input, during bridge verification, or during save.
5. Do not share the SQLite database or VS Code user-data profile. They contain
   local paths and session-specific data.

Automated tests use fake keyboards and bridge peers. They validate CodeFlow's
control flow, not real Win32 input delivery or the behavior of installed VS Code
extensions. For that evidence, follow `docs/MANUAL_TESTS.md` on the target
Windows desktop.
