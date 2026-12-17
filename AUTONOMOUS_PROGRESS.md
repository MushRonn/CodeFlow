# CodeFlow Autonomous Progress

## Current status

The bridge timeout and stale-session configuration paths have been patched and
automated-test coverage added. The latest live session did not complete.

## Root-cause work completed

- Diagnosed the latest PHP mismatch precisely: at normalized source index 6533,
  CodeFlow had typed the space after `<?=`; VS Code/Intelephense then inserted
  ` ?>` automatically. The editor document became the expected prefix plus
  ` ?>`, so exact verification correctly stopped rather than letting the
  generated characters corrupt the rest of the file.
- Added the temporary workspace setting
  `intelephense.shortOpenEchoAutoClose: false`. This is distinct from VS Code's
  `editor.autoClosingBrackets` setting and is restored with the rest of the
  temporary workspace settings when the typing session ends.
- Diagnosed the next live failure: the isolated VS Code profile used the
  default `workbench.startupEditor: "welcomePage"` and enabled its welcome
  sign-in card. The modal displaced the destination editor; bridge verification
  then reported `active document: none` and stopped typing safely. VS Code's
  bundled onboarding code revealed that the separate 2026 sign-in wizard is
  controlled by `workbench.welcomePage.experimentalOnboarding`, and its
  onboarding service short-circuits on the supported `--skip-welcome` CLI
  option. CodeFlow now passes that option and disables the experiment, sign-in
  card, and install walkthroughs in its isolated profile.
- The next live run opened the correct `css/login.css` document and verified
  its first two characters, then lost foreground focus. The screenshot and run
  show an installed Mermaid Preview change-notes tab and extension notification
  taking focus, plus the Chat sign-in sidebar. Typing windows now use a
  dedicated empty `--extensions-dir` (while retaining CodeFlow's development
  companion), hide Chat's secondary sidebar, and hide its title-bar sign-in
  control.
- The latest request showed a confirmation dialog appearing after
  `allowlist.php` completed. The worker now asks for destination confirmation
  once before the first file it will type; after that file completes and is
  saved/verified, it automatically advances through remaining queued files.
  The VS Code controller reuses the same isolated window after the first file
  instead of spawning a new window for each destination. Stop/skip behavior
  remains available at the initial confirmation, and errors/focus loss still
  stop the run safely.
- Found and fixed the VS Code launch/Popen path so normal and companion launches
  now both execute.
- Changed the companion extension to activate immediately instead of waiting
  for `onStartupFinished`.
- Added environment fallback values for bridge port and token, independent of
  workspace settings loading.
- Added session-specific companion bridge logging and include the log tail in
  activation failures.
- Added `--disable-workspace-trust` only for companion-development launches.
- Added a session-specific VS Code user-data directory so a prior extension
  host cannot reuse an old bridge port or token.
- Kept a slow request timeout from closing the authenticated socket and ignored
  authenticated responses belonging to timed-out prior requests.
- Logged extension state requests and returned extension errors through the
  bridge instead of leaving Python to wait without diagnostic context.
- Preserved character-by-character Win32 `SendInput` typing and fail-closed
  document verification.

## Automated validation

- Full suite: 135 passed, 1 skipped.
- Focused bridge/VS Code tests: 23 passed.
- Focused keyboard/worker/bridge tests passed before the latest bridge recovery
  additions.
- 300-line PHP exact-reproduction regression remains in the worker tests.
- Extension JavaScript syntax, Python compileall, and `git diff --check` passed.

## Live test status

- Saved WPM: 45.
- Source: `local source folder`.
- Destination:
  `local destination folder`.
- Existing source `admin/allowlist.php` was not modified.
- Latest destination retry opened `css/login.css`, verified the first two
  characters, and stopped when another VS Code extension took focus; preserve
  that partial destination for inspection.
- Logs from the subsequent project run show `admin/dashboard.php` connected to
  bridge port 64661, opened the exact editor, typed and verified character 1,
  then timed out waiting for the next editor state. The bridge marked the socket
  lost and stopped before the next character could be verified.
- A later attempt listened on port 64779 while the extension output channel
  kept reconnecting to stale port 64661 (`ECONNREFUSED`). No keyboard input was
  sent in that attempt.
- The new isolated-profile and stale-response changes have not yet been
  confirmed in an actual VS Code typing session.
- The new Intelephense setting has automated configuration coverage but has not
  yet been confirmed in an actual VS Code typing session.
- The welcome-screen suppression settings have automated configuration
  coverage but still need confirmation in an actual VS Code typing session.
- The isolated extension directory and Chat/sidebar suppression have automated
  launch/configuration coverage but still need confirmation in an actual VS
  Code typing session.
- Automatic multi-file advancement and same-window reuse have focused automated
  regression coverage; live multi-file completion still needs verification on
  the user's Windows desktop.
- A live retry was attempted after the changes, but desktop automation was
  interrupted by detected user input while selecting the Queue tab. No further
  UI actions were forced.

## Remaining limitation

Actual Windows/VS Code character receipt could not be confirmed in this session
because the desktop automation guard blocked UI operations. Automated tests
cannot prove real `SendInput` delivery or VS Code document receipt.

## Resume steps

1. Start CodeFlow with `start.bat`.
2. Open Session History or scan the existing source folder.
3. Restore only the intended existing source file in the queue.
4. Use a new empty destination or explicitly choose Restart From Beginning for
   an incomplete destination.
5. Confirm the exact destination editor.
6. Leave the isolated destination VS Code window foregrounded.
7. Check the per-session `.bridge.log` if connection or state verification
   fails.
8. Compare the final saved destination byte-for-byte with the source.

