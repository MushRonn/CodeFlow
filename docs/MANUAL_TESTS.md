# Manual Windows testing

Run these checks on Windows 10 with VS Code installed. Record the result and
CodeFlow/VS Code versions. Automated tests cannot verify real desktop focus,
Win32 input injection, global hotkey delivery, or Windows restart behavior.

## Install and scanner

| # | Test | Expected |
|---|------|----------|
| 1 | Run `setup.bat` from a clean checkout | `.venv` is created and dependencies install; failures are reported. |
| 2 | Run `start.bat` | CodeFlow opens without a console traceback. |
| 3 | Scan a small project with LF and CRLF files | Explorer reports each file; source line endings remain unchanged. |
| 4 | Scan a project with 5,000+ files | UI remains responsive and scan progress updates. |
| 5 | Select files, prepare into a separate destination | Folders/empty files are created; source hashes and bytes remain unchanged. |
| 6 | Choose same/overlapping source and destination folders | An error is shown before any destination changes. |
| 7 | Prepare with a conflicting file | Skip/Overwrite prompt appears; Skip preserves the destination and Overwrite is explicit. |
| 8 | Prepare with binary assets enabled | Assets are copied at the same relative paths; existing files follow the selected policy. |
| 9 | Prepare into a read-only or denied destination | A clear permission error is reported; CodeFlow remains open. |

## Typing and VS Code

| # | Test | Expected |
|---|------|----------|
| 10 | Start typing with VS Code missing or the executable path invalid | Clear error; no keyboard input is sent. |
| 11 | Start typing a file with VS Code open | CodeFlow opens a session-isolated VS Code profile and extension directory with only its temporary companion extension, opens the exact destination editor without welcome/sign-in UI, then requires that VS Code window to be foreground before typing. |
| 12 | Confirm the first queued destination and complete it with more queued files remaining | The verified file completes, CodeFlow reuses the same VS Code window for the next destination, and continues without another confirmation prompt. |
| 13 | At the first destination prompt, select Stop or Skip | Stop ends the session before input; Skip marks only that file skipped and asks confirmation for the next destination. |
| 14 | Confirm the first destination, then keep focus outside its VS Code editor | Typing waits; it does not type into CodeFlow or another application. |
| 15 | Confirm the first destination, then allow the VS Code destination editor to be foreground | Characters appear one at a time; the clipboard is not changed by CodeFlow. |
| 16 | Type nested Python/PHP/JavaScript, including PHP `<?=` tags, spaces, tabs, comments, blank lines, and consecutive newlines | Saved text matches source characters and indentation exactly; PHP tools do not inject a closing tag; LF and CRLF are preserved. |
| 17 | Switch focus to Notepad during typing | Typing stops before additional characters are sent and reports focus loss. |
| 18 | Select Realistic, Balanced, and Instant modes at different WPM values | Realistic has the longest pauses, Balanced shorter pauses, Instant no intentional delays. |
| 19 | Press F8 during a long file, then press F8 again | Typing pauses and resumes; progress remains accurate. |
| 20 | Press Esc during a long file | Typing stops promptly; file is marked interrupted and offers verified-checkpoint resume or restart. |
| 21 | Compare saved output with source | Decoded text, indentation, and uniform LF/CRLF line endings match exactly. |
| 22 | Retry a skipped/failed/interrupted file | Choose resume or restart; resume proceeds only when the saved destination exactly matches its verified checkpoint. |
| 23 | Queue an empty file | It is created empty; it is not sent through the typing engine. |
| 24 | Select and preview a saved HTML destination | The default browser opens the local destination file. |

## Sessions, hotkeys, and AI

| # | Test | Expected |
|---|------|----------|
| 25 | Complete multiple files and open Session History | File statuses and attempt counts are visible. |
| 26 | Stop during typing, close CodeFlow normally, reopen, choose history | Interrupted file can be retried; completed files remain completed. |
| 27 | Simulate an application crash while a file is in progress, then restart | SQLite recovery marks the active file interrupted and offers session history. |
| 27 | Press F9 while CodeFlow is open but idle | The prepared queue starts; no active text editor is modified before confirmation. |
| 28 | Check F8/Esc while typing and after the session finishes | They pause/stop during typing; after typing they are not registered by CodeFlow. |
| 29 | Run without Ollama installed | Application remains fully usable; analysis reports that Ollama is unavailable. |
| 30 | Run Ollama locally, refresh model list, analyze selected source | Models appear; analysis is advisory and source/destination files are not changed. |
| 31 | Enter a non-loopback Ollama URL | CodeFlow rejects it before any source is sent. |
| 32 | Run Python/JSON syntax checks on valid and invalid files | Python/JSON syntax errors are shown; other languages are not claimed to be statically validated. |
| 33 | Type a very long line and a file with many lines with cursor tracking enabled | Word wrap keeps long lines readable; the active line remains visible with smooth scrolling. |
| 34 | Disable cursor tracking in Settings and type a long/multi-line file | CodeFlow still disables text-changing editor automation; normal user scrolling/wrapping preferences are not overridden. |
| 35 | Type files with CR-only or mixed line endings | CodeFlow refuses before sending input and explains that only uniform LF/CRLF can be reproduced exactly. |
| 36 | Start typing and confirm the destination path | CodeFlow hides, prepares an empty target with the source EOL, opens it in VS Code, and waits until that editor is foreground. |
| 37 | Press F10 during a session | CodeFlow appears and typing pauses; press F10 again to hide it. |
| 38 | Click Pause while VS Code is the active editor | Typing pauses without marking the file failed when focus moves to CodeFlow. |
| 39 | Resume from the CodeFlow button or F8 while CodeFlow is visible | CodeFlow hides and resumes only when VS Code has focus; otherwise typing reports focus loss without sending characters elsewhere. |
| 40 | Run a representative queue for an extended session and periodically pause/resume | No UI/worker crash; progress, file status, save verification, and stop/recovery remain responsive. |
| 41 | Queue two or more new text files in different folders and type them | After each verified save, the next destination file is created and opened automatically; all saved contents match their sources. |
| 42 | Overwrite an existing destination whose line ending differs from the source | After the explicit overwrite and per-file confirmation, the existing target is reset before VS Code opens it; saved text and LF/CRLF match the source exactly. |
| 43 | Interrupt after a checkpoint, then resume | The saved prefix remains intact; retry continues from its verified character position and produces an exact final file. |
| 44 | Simulate dropped keyboard input at any character | The companion extension detects that the in-memory document/caret did not receive the submitted character, stops before the next character, and leaves the last verified checkpoint intact. |
| 45 | Simulate elapsed typing time beyond 45 minutes | The typing engine continues without a whole-session timeout; checkpoints and final verification remain active. |
| 46 | Keep the destination editor focused throughout typing | CodeFlow selects the editor group once before typing and does not inject editor-switch shortcuts between characters. |
| 47 | Run the exact Travel Weather Planner sample through CodeFlow ten times in VS Code | Each saved destination is byte-for-byte identical to its UTF-8 source, including line endings, indentation, punctuation, and the final newline; every run verifies its first character before continuing. |
| 48 | Type 10-, 100-, and 1,000-character files plus nested code and punctuation/Unicode | Each destination is read from disk after the first character and after save, then compared with its original source; any mismatch fails the file and preserves the partial output. |
| 49 | Simulate Windows accepting a keyboard event without the destination document receiving it | CodeFlow records API acceptance separately from document receipt, reports the exact mismatch, sends no subsequent character, and leaves the last verified checkpoint intact. |
| 50 | Open a same-basename file from another folder or leave another file active | CodeFlow requires the exact destination path in VS Code's active-editor title and refuses to type into an ambiguous/mismatched document. |
| 51 | Disable or prevent activation of the temporary companion extension | CodeFlow fails closed before sending keyboard input and reports that editor verification is unavailable. |
| 52 | Keep the editor active while typing a long file with the companion extension | Every character is confirmed in the active VS Code document and the caret position advances; the final saved file exactly matches the source. |

If a destination mismatch or focus error occurs, stop immediately, inspect the
destination file, and use **Retry Failed** only after confirming the path.
