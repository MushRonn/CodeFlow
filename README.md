# CodeFlow

CodeFlow is a local-first Windows desktop application that reconstructs a
project in a separate destination by typing its text files as keyboard events
into Visual Studio Code. Source files are read-only to CodeFlow.

## Install and run

Requirements: Windows 10, Python 3.10 or newer, and Visual Studio Code. On a
fresh checkout, open Command Prompt in the project folder and run:

```bat
setup.bat
start.bat
```

Equivalent manual commands:

```bat
python -m venv .venv
.venv\Scripts\activate.bat
python -m pip install -r requirements.txt
python main.py
```

Run the automated tests with:

```bat
.venv\Scripts\python.exe -m pytest -q
```

## Use

1. In **Project Explorer**, select separate source and destination folders.
2. Select **Scan Project**, then choose the files and optional binary assets.
3. Select **Build Queue and Prepare Destination** and review the conflict choice.
4. Open **Queue**, select **Start Typing** or press **F9**.
5. For each file, review and confirm the displayed destination path. CodeFlow
   creates or resets the destination file according to the selected conflict
   policy, opens it in a new VS Code window, and confirms the active editor
   through CodeFlow's temporary VS Code companion extension before sending
   keyboard input. Every character is checked against the in-memory document
   and caret before typing continues. Once a save is verified, it proceeds to
   the next queued file.
6. Press **F10** to show/hide CodeFlow. Showing the window during a session pauses
   typing. Press **F8** after returning to the destination editor to resume;
   **Esc** stops during an active typing session. The queue also has Pause and
   Emergency Stop buttons.

Use **Session History** to inspect saved sessions and restore an interrupted
queue. Before continuing past the first keyboard character, CodeFlow saves the
destination and verifies that exact first-character prefix. It then saves and
verifies checkpoints every 100 characters. A retry can resume only when the
destination exactly matches its saved prefix, or restart the incomplete file
after explicit confirmation.
Completed outputs are saved and checked against the source text (uniform
LF/CRLF line endings are checked exactly). A destination already matching its
source is preserved instead of being typed over again.

The database is `database\codeflow.sqlite3`; settings are stored in
`config\settings.json`; logs are in `logs\codeflow.log`.

## Features

- Recursive scanner, extension/folder exclusions, encoding and line-ending
  detection, binary/empty/unsupported classification, and source content
  fingerprints.
- Project tree selection, folder structure reconstruction, optional binary
  asset copying, conflict Skip/Overwrite handling, and safe path checks.
- Real Windows `SendInput` keyboard events, layout-independent Unicode,
  configurable WPM and Realistic/Balanced/Instant modes, pause/resume/stop,
  per-character foreground checks, and live queue progress. Input is bound to
  the VS Code window whose title identifies the full destination path. A
  temporary companion extension additionally confirms the active editor path,
  exact in-memory document text, and caret after every keyboard character. The
  extension is read-only; source text is still entered only through Windows
  keyboard events.
- VS Code file opening, explicit per-file destination confirmation,
  temporary session-only editor settings, auto-save, and exact post-save text
  verification for LF and CRLF files.
- Optional VS Code cursor tracking with word wrap and smooth scrolling while
  typing. CodeFlow disables editor auto-indent, auto-closing pairs, and
  formatting triggers in its temporary workspace so keyboard events reproduce
  source text instead of invoking editor transformations.
- SQLite session history, per-file status, retry counts, verified character
  checkpoints, and interrupted-session recovery.
- Optional Ollama model discovery and advisory code analysis through localhost
  only. Built-in syntax checks cover Python and JSON. AI never writes files.
- Local HTML preview for completed destination files.

## Safety and known limitations

- CodeFlow never uses the clipboard to enter source text. It never writes to the
  selected source tree. Source hashes are checked after scanning and again
  before typing; source/destination overlap and same-file links are rejected.
- Typing is stopped if the foreground process/window is wrong, the companion
  extension reports a different active document, or the document/caret does
  not match the just-submitted character. The extension runs only in the
  temporary typing workspace and communicates with CodeFlow over an
  authenticated loopback socket; if it cannot connect, no keyboard input is
  sent.
- CodeFlow temporarily selects UTF-8 and the source file's uniform LF or CRLF
  setting in its dedicated workspace. Verification compares decoded text
  exactly; source encodings/BOMs are not preserved. Mixed and CR-only line
  endings are rejected before typing because VS Code's Enter key cannot
  reproduce them reliably.
- Windows keyboard injection can be blocked by User Account Control when VS
  Code runs elevated. Run CodeFlow and VS Code at the same privilege level.
- CodeFlow opens a dedicated temporary VS Code workspace for typing. It does
  not edit user settings or destination `.vscode` files. Editor overrides are
  cleared when the session ends and recovered on the next launch after a crash.
- Uniform LF and CRLF line endings are reproduced and verified exactly. Files
  with mixed or classic CR-only line endings are stopped before typing because
  VS Code cannot reproduce those reliably through Enter key events.
- F9 is registered globally while CodeFlow runs; F8 and Esc are registered
  only during active typing; F10 toggles CodeFlow visibility. If Windows refuses
  F9 or F10 registration, CodeFlow stays visible and reports the error. F8 and
  Esc registration errors are reported in the status bar; use the visible
  controls as a fallback.
- Static syntax validation is implemented for Python and JSON. Other languages
  are analyzed only if an optional local Ollama model is configured.
- The application has automated tests, but real VS Code typing, global hotkeys,
  Windows restart recovery, and Ollama operation still require the manual tests
  in `docs\MANUAL_TESTS.md` on the target machine.

## Optional local Ollama

Install Ollama separately, start its local service, and download a model, for
example:

```bat
ollama serve
ollama pull qwen2.5-coder
```

In CodeFlow **Settings**, enable local analysis, use the default
`http://127.0.0.1:11434`, refresh the model list, and choose a model. Analysis
is requested only when **Analyze Selected Locally** is selected. Non-loopback
URLs are rejected so source code is not sent to an external service.
