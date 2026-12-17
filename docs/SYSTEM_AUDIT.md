# CodeFlow system audit

Audit date: 2026-12-17
Baseline: `135 passed, 1 skipped` with the current working-tree edits.

## Architecture

CodeFlow is a PySide6 Windows desktop application. `main.py` loads settings,
recovers abandoned VS Code workspaces and SQLite sessions, then starts
`MainWindow`.

| Area | Components | Responsibility |
|---|---|---|
| UI | `ui/main_window.py`, `ui/project_explorer.py`, `ui/queue_view.py`, `ui/settings_window.py`, `ui/dashboard.py` | Collect paths and selections, show queue/session state, route worker signals, expose controls. |
| Background work | `ui/workers.py` | Scan, type, checkpoint/save, verify, recover, and analyze without running typing in the UI thread. |
| Keyboard/editor | `core/typing_engine.py`, `core/vscode.py`, `core/editor_bridge.py`, `vscode_extension/` | Generate Win32 `SendInput` events, guard the foreground window, open a temporary VS Code workspace, and read the active document over an authenticated loopback bridge. |
| Project handling | `core/scanner.py`, `core/file_manager.py`, `core/models.py` | Scan and classify files, validate source/destination separation, create the queue and destination structure, and optionally copy binary assets. |
| Persistence | `database/sessions.py`, `core/settings.py` | Store settings and session/file state, hashes, attempts, and verified checkpoints. |
| Other features | `core/hotkeys.py`, `ai/ollama.py`, `core/logging_setup.py` | Register Windows hotkeys, optional loopback-only Ollama analysis, and rotating diagnostics. |

Typing uses `SendInput`, then asks the companion extension for the active file,
full in-memory document, and caret after each character. It periodically saves
and verifies checkpoints and performs a final disk comparison. The app does
not use the clipboard or write text source files directly.

## Findings

| Severity | Finding | Evidence / root-cause hypothesis | Recommended action |
|---|---|---|---|
| High, fixed locally | Pause/focus transitions were not consistently coordinated. | `TypingEngine` checked foreground focus immediately after document verification. If CodeFlow was shown while a verification request was in flight, the worker could see CodeFlow foreground before observing the pause flag and fail the file. A new deterministic regression reproduced this: the worker exited with `FocusLostError` after the first verified character. | `_check_active` now waits while paused, allows a one-second foreground restoration window after resume, and still fails closed when focus remains elsewhere. Regression and related keyboard/worker/UI tests pass (49 passed). A narrow physical focus race around global `SendInput` cannot be made atomic with foreground checks and remains a Windows integration test requirement. |
| High | The active document is verified, but editor text-input focus is inferred. | The bridge reports `activeTextEditor`; it does not report whether the caret widget currently has keyboard focus. `Ctrl+1` requests the editor group, and per-character document/caret verification catches most wrong-target delivery after one event, but this is not an atomic proof before `SendInput`. | Keep the foreground-window guard, explicitly focus the editor through VS Code, verify the document/caret before the first event, and document the residual Windows focus race. Test focus changes to panels and inputs inside VS Code. |
| High, confirmed case | PHP short echo auto-close caused a verified mismatch. | The 2026-12-17 log shows source text ending at `<?= ` while the VS Code document contained an added ` ?>`. This is an editor transformation, not evidence that Windows dropped a key. The current working tree adds `intelephense.shortOpenEchoAutoClose: false` and a regression assertion. The automated suite passed with this change; live confirmation is still needed. | Retain the temporary workspace setting; verify it is restored with other overrides and run a real PHP `<?=` typing test in VS Code. |
| Medium | Full document text is sent over the bridge after every character. | `verify_document` requests and compares the entire editor document each time. Total transferred text grows quadratically with file length, which can increase latency and trigger timeouts for large files. | Measure bridge latency and payload sizes at 1k, 12k, and larger files. If needed, add a bounded incremental verification protocol while retaining exact prefix/caret and final disk verification. |
| Medium, fixed locally | Balanced mode ran faster than the configured WPM while the UI showed a nominal-WPM estimate. | The old random multiplier of 0.25–0.7 averaged 0.475, making ordinary Balanced characters arrive about twice as fast as the selected WPM before bridge/save overhead. | Balanced now varies from 0.8–1.2 around the configured rate, with small punctuation pauses. Settings explain that estimates exclude editor verification and save overhead. A deterministic timing test was added. Real measured throughput still requires a desktop run. |
| Medium | Preparation and session hashing run on the UI thread. | `MainWindow._on_prepare` calls directory creation/copying and `SessionStore.create_session`, which hashes each source file synchronously. Large projects or assets can make the UI appear frozen. | Move preparation and session snapshotting into a worker with progress/cancel reporting; keep confirmation dialogs on the UI thread. |
| Medium | Startup recovery marks every `in_progress` database row interrupted. | `SessionStore.recover_interrupted` updates all matching rows without checking whether another CodeFlow process still owns that session. There is no single-instance lock or process ownership field in the session table. | Add a single-instance guard or per-session owner PID/lease and only recover sessions whose owner is confirmed dead. Test two concurrent app instances. |
| Low | Temporary user-data profiles and bridge logs accumulate. | Workspaces are session-specific and recovery clears workspace settings, but profile data and diagnostic logs are not removed when VS Code may still be using them. | Define safe retention and cleanup rules that do not delete a profile while its VS Code process is active. |
| Low | Log and bridge data are useful but have separate retention/inspection paths. | Main logs rotate in `logs/`; per-session bridge logs live beside temporary workspaces. Users need to correlate both to diagnose a failure. | Add `docs/DIAGNOSTICS.md` with session ID, stage names, rotation paths, mismatch interpretation, and a safe manual collection procedure. |

## Existing safeguards

- Scanner skips symlinks, fingerprints supported source files, detects encodings,
  classifies binary/empty/unsupported files, and supports cancellation.
- Destination validation rejects same/overlapping trees and unsafe relative
  paths. Text is not written directly by the file manager.
- Source content is re-hashed before typing; resumptions require exact equality
  with a persisted checkpoint.
- The worker distinguishes pending/completed/failed/interrupted/skipped files,
  and exceptions are logged and signaled to the UI.
- The editor bridge authenticates a loopback connection, rejects stale request
  responses, verifies the active file and caret, and fails closed on divergence.
- The baseline automated suite covers scanner, destination safety, settings,
  sessions, keyboard event structure, worker behavior, editor bridge, UI logic,
  and VS Code workspace configuration.

## Unverified behavior and test plan

The baseline suite is mocked for Windows desktop APIs. It does not demonstrate
that real `SendInput` reaches VS Code, that the foreground transition behaves
correctly on this desktop, or that the Intelephense option takes effect in the
installed extension version. No real 20-run or 45-minute desktop test is
claimed.

Required manual checks on the target Windows machine:

1. Type a one-character file and compare the saved bytes with its source.
2. Repeat with 3, 10, 100, 1,000, and 12,000+ characters, including PHP `<?=`,
   punctuation, tabs, Unicode, long lines, and LF/CRLF.
3. Pause while a bridge response is pending, show CodeFlow during typing, and
   resume after VS Code is foregrounded. Confirm it does not fail or send text
   into CodeFlow.
4. Switch to another application and to VS Code panels/inputs. Confirm typing
   stops safely and logs identify the stage.
5. Repeat short files 20 times; type multiple files; test a run longer than 45
   minutes; exercise stop, save failure, crash recovery, checkpoint resume, and
   restart.
6. Confirm final saved content and line endings against the untouched source.

## Priorities

1. Fix and test pause/resume synchronization around verification and injection.
2. Confirm the Intelephense auto-close override in a live PHP typing run.
3. Establish mode-aware speed estimates and bridge performance measurements.
4. Address UI-thread preparation and multi-instance recovery safety.
5. Add diagnostic instructions and complete the manual acceptance matrix.
