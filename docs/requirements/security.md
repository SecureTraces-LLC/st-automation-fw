# Security

## Access to apps

Cases and agents use the app's UI or public API. App database connections, queries, and schema or data changes
are forbidden in every environment.

Writes run only against non-production environments. When `production: true`, the pytest plugin refuses the run
before any fixture runs unless every selected case has the `read_only` tag. Only cases that change nothing use
that tag.

## Secrets

- Keep secret values out of git. Set passwords, tokens and API keys through a vault, a protected CI variable,
  the shell that starts the run or the project's git-ignored `.env`.
- Secret names match `^[A-Z][A-Z0-9_]*$`. Reserved names include `PYTHONPATH`, `LD_PRELOAD`, names beginning
  with `STA_FW_`, names on the [catalogue child's allowlist](framework.md#catalogue-in-a-child-process), and the
  desktop session and browser location variables the notification and sign-in browser children get, so a
  secret never reaches them under one of those names.
- A run resolves secrets only for the selected environment's `secrets:` names. It uses a nonempty process
  value first. If that value is unset or empty, it uses a nonempty value from `.env`. It leaves `${...}` literal
  in `.env` so one value cannot pull in another secret.
- Test imports and `--collect-only` can read inherited environment variables, including secrets. The plugin
  fills missing or empty declared variables after collection, before the first test. It restores the entries
  it changed at the end of the session.
- `sta_fw.secrets.secret(name)` reads one environment variable. It refuses undeclared names during a run so every
  value it reads can be masked. Missing or empty variables fail with the name only. A value shorter than 4
  characters blocks the run and the error names the variable.
- `App.secret(name)` restricts the accessor to that app's declared names. This keeps declarations with the app.
  Trusted case code runs as the user and can read its process environment directly.
- The returned `Secret` prints as `Secret(NAME=****)` to keep its value out of tracebacks, logs and reports.
  Call `reveal()` only where the value goes into a page or a header.
- Agents never ask for, read, print or store real credentials. A run fails if it needs a credential the user
  has yet to set.
- Setup's "Passwords and keys" writes a typed value straight into the project's git-ignored `.env` on this
  computer. The value travels only from the page to the local dashboard (which the request guard limits to this
  user's browser), is never shown, sent back to the page or logged, and the input is cleared after the save. The
  input is a password field that browsers are asked not to save. A value set by the computer's own settings is
  listed but not editable there, because it would win over `.env` anyway.
- Apart from that `.env` write, the framework stores no passwords. If a helper needs to store a password hash, it uses Argon2id (`argon2-cffi`).
  It uses bcrypt only if the target system requires it. Plaintext and fast hashes are forbidden.

## Child processes

- The catalogue collects trusted project code in a child process without a sandbox. It excludes `.env` values,
  secrets, `PYTHONPATH` and `STA_FW_*` from the child environment.
  See [Catalogue in a child process](framework.md#catalogue-in-a-child-process) for the allowlist and limits.
  Ordinary pytest collection inherits its caller's variables, as described under [Secrets](#secrets).
- A framework-started run inherits the caller's environment. It drops secret names declared only by other
  environments and keeps names shared with the selected environment. For example, `qa` drops names declared
  by `prod` alone. On Windows, name matching ignores case. The framework also drops `PYTEST_ADDOPTS` and
  `PYTEST_PLUGINS` so shell settings cannot change what runs.

- The desktop notification for a [case that waits for a person](framework.md#sign-ins-that-need-a-person) gets
  the catalogue child's allowlist plus the desktop session variables (`DISPLAY`, `WAYLAND_DISPLAY`,
  `DBUS_SESSION_BUS_ADDRESS`, `XDG_RUNTIME_DIR`, `XDG_CURRENT_DESKTOP`, `XDG_SESSION_TYPE`), never a secret. Its
  title and text reach PowerShell and `osascript` through two environment variables, so no case or blocker text
  becomes part of a command.
- The sign-in browser child gets the same, plus the folder variables Playwright needs to find an installed
  browser (`PROGRAMFILES`, `PROGRAMFILES(X86)`, `PROGRAMW6432`, `HOMEDRIVE`, `PLAYWRIGHT_BROWSERS_PATH`,
  `XDG_CONFIG_HOME`), never a secret.

Stop signals the run's process tree, including browsers. The process handler reports whether all tracked
processes ended after a bounded wait. Another termination call can retry survivors.

| Platform | Process handling |
|---|---|
| Linux | Checks the recorded start time of known descendants. Uses a `pidfd` when available. |
| Other POSIX systems | Finds descendants by parent PID and signals them without a start-time check. |
| Windows | Terminates the run's Job Object. |

On Linux, a process file descriptor (`pidfd`) and the start-time check help avoid signalling a reused PID.
If opening a pidfd fails and the process is still present, the framework checks the start time before signalling
by PID. On POSIX systems the framework signals the unreaped child directly because its PID is still reserved.

## Dashboard requests

The dashboard listens only on `127.0.0.1`, has no sign-in and trusts programs running as the same user.
Its ASGI middleware checks dashboard pages, Socket.IO polling and WebSocket requests. It closes a refused
WebSocket upgrade before acceptance, which the client sees as HTTP 403.

| Header | Rule for HTTP and WebSocket requests |
|---|---|
| `Host` | Every request needs exactly one `Host` equal to `127.0.0.1:<port>` or `localhost:<port>`. |
| `Origin` | If sent, it must appear once and match a dashboard origin for that port. The guard refuses `null`. |
| Missing `Origin` | Allowed only for HTTP `GET`, `HEAD` and `OPTIONS`. WebSocket requests require `Origin`. |
| `Sec-Fetch-Site` | Optional. If sent, it must appear once and be `same-origin` or `none`. |

The dashboard origins are `http://127.0.0.1:<port>` and `http://localhost:<port>`. The guard ignores case in
header names and values and trims surrounding whitespace from `Sec-Fetch-Site`. The `Host` check prevents DNS
rebinding. The fetch-site check prevents another site or localhost port from loading the dashboard in a script
or image tag.

Refused HTTP responses carry `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY` to
prevent framing. On allowed HTTP responses, the guard adds either header if it is absent.
The dashboard shows data as escaped text and keeps secret values off the page.

## Switch project

Switch project lists folder names on this computer to the dashboard page, which the request guard limits to
the same user's browser. Listing a folder reads no file contents. Choosing a test project reads only its
`automation.yaml` with the safe YAML loader. No project code runs until the person confirms a project whose
name and path the page shows; the launcher then starts that project's own launcher, as a double-click would.

The switch file is new for each dashboard. On Linux and macOS `mktemp` creates it readable only by the user.
On Windows it lives in the user's own `%TEMP%`. The launcher starts the next launcher only when the line names a
folder that holds one. Runs never see `STA_FW_SWITCH_FILE`, because the child environment drops `STA_FW_*`.

## Setup tools

Setup starts `uv`, Git, the file manager and installers without standard input. Each inherits the collector's
environment allowlist plus the additions below. Other shell variables stay out of these processes.

| Tool | Extra environment variables |
|---|---|
| `uv` | Every variable starting with `UV_`, including any credentials in those variables. |
| Git | None. |
| File manager | The desktop session variables below. |
| Bun and Allure installers | Proxy variables and `BUN_INSTALL`, excluding names declared as secrets. |

- `DISPLAY`, `WAYLAND_DISPLAY` and `DBUS_SESSION_BUS_ADDRESS`
- `XDG_RUNTIME_DIR`, `XDG_CURRENT_DESKTOP` and `XDG_SESSION_TYPE`

Setup's `Fix` button shows the install command and requires confirmation (`y` in a terminal). The installers
inherit home and `PATH` through the allowlist. Setup uses Bun to install Allure. Proxy variables can contain
credentials, so the framework masks proxy URLs and credentials in installer output. Tests never run a real installer.

Setup downloads Bun's official installer and the client launcher downloads uv's official installer. Both use
HTTPS and a private temporary folder, then run the script only after the download succeeds. The uv launcher
removes its temporary folder afterwards and prints manual instructions when the user declines or installation
fails. See [Setup fixes](framework.md#setup-fixes) and [Launchers](framework.md#launchers) for availability.

| Installer | Platform | Download and execution |
|---|---|---|
| Bun | Windows | Downloads `https://bun.com/install.ps1` without redirects and runs it with the system PowerShell. Setup asks for confirmation. |
| Bun | Linux and macOS | Downloads `https://bun.com/install` with the curl flags below and runs it with `bash`. Setup asks for confirmation. |
| uv | Windows | Downloads `https://releases.astral.sh/installers/uv/latest/uv-installer.ps1` without redirects and runs it with the system PowerShell after `y` or `Y`. |
| uv | Linux and macOS | Downloads `https://releases.astral.sh/installers/uv/latest/uv-installer.sh` with the curl flags below and runs it with `sh` after `y` or `Y` from a terminal. |
| Git | Windows | Resolves `winget.exe` on PATH outside the project. After `y` or `Y`, runs `winget install --id Git.Git -e --source winget` so WinGet fetches and installs the exact package from its named source. |

Windows uses `%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe` so a project copy cannot run.
Bun uses the command below. The uv launcher uses the same options with the uv URL and a private
`uv-installer.ps1` destination under `%TEMP%`.

```powershell
Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -Uri https://bun.com/install.ps1 `
    -OutFile './bun-install.ps1' -ErrorAction Stop
```

The uv launcher also enables TLS 1.2 in Windows PowerShell before the download, because older .NET defaults
offer only TLS 1.0 and 1.1. The system PowerShell runs the downloaded file with
`-NoProfile -NonInteractive -ExecutionPolicy Bypass -File`.
On Linux and macOS, curl disables user configuration, requires TLS 1.2 or later and follows HTTPS redirects
only. Bun uses the command below. The uv launcher uses the same curl options with the direct uv URL and writes
`uv-installer.sh` into a folder created with `mktemp -d`.

```sh
curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL https://bun.com/install -o ./bun-install.sh \
  && bash ./bun-install.sh
```

## Work and output folders

- Keep the work folder, which holds the database and traces, on a local disk outside OneDrive, network shares and
  all git working trees. The output folder must also be outside every git working tree. A project run checks the
  work folder before writing there and refuses to start when a check detects a placement problem.
  See [Folders](framework.md#folders) for platform checks.
- The framework refuses links when reading or writing its database, SQLite's companion files such as `-wal`,
  `run.lock`, the backups folder and backup candidates. It opens backup candidates without following links or
  blocking on a named pipe (FIFO). It refuses a link or reparse point, such as a Windows junction, at
  `<work>/runs` before writing.
- If two projects map to the same folder, the framework refuses to read, record into or restore the other
  project's owned history. A database or restored backup with no recorded owner can be claimed. Backup
  replacement checks the header's project ID. A zero `application_id` does not block replacement by itself.
- A backup preserves the live database's contents and existing masking. The framework creates it in the work
  folder and copies it to the output folder so SQLite never opens a file in a synced folder.

## Masking stored text

The run recorder masks known secret values with `****` in text fields such as step titles and errors, failure
messages and selection text. The run starter masks run output. Masking covers these forms too.

- Python `repr()` escapes.
- URL encoding from `quote` and `quote_plus`.
- JSON with or without `\u` escapes.
- Standard and URL-safe base64, including values inside a Basic auth header.
- The first or last part of a value beside `...` in a long string shortened by pytest, if the fragment is at least
  3 characters long.

The framework removes the project folder prefix so paths are relative. It shows the folder itself as `.` and uses
`~` for paths under the user's home folder. It keeps the first 2,000 characters of masked text, or the last 2,000
for errors because the failing line is at the end. The run starter removes secret fragments from the start of a
cut output tail and the end of output still being written.

Masking replaces longer forms first so a shorter value cannot leave part of a longer one visible. It runs
before truncation so a value crossing the cutoff cannot leave a fragment.

The recorder keeps identifiers and file paths as written. The run refuses parametrized variant IDs that contain
a known secret because those IDs key the history and name screenshots and traces.

## Traces and screenshots

Each app browser context records a Playwright trace with screenshots, DOM snapshots before and after actions,
network requests and responses, and console messages. Source capture is off. Recording takes time and disk
space even when the framework discards the trace. Traces can contain typed text, cookies and tokens. Plain
and recorded project runs use the same trace settings. Saved traces stay in the local work folder.

| Setting | Traces saved |
|---|---|
| `traces: failed` (default) | Cases already marked `failed` or `error` when the app fixture closes. |
| `traces: all` | Every case with a trace. |

A teardown-only error can be reported after the fixture closes, so it can leave no trace in `failed` mode.
The framework discards the other traces. It never publishes traces or puts them in reports.
The one way a trace leaves the work folder is History's "Share this run" zip, and only when the person ticks
"Browser recordings". That box starts unticked and is offered only for runs made on this computer that saved
traces. Ticking it shows a warning that a recording can hold a live sign-in. Each trace is read through the
same checks as opening it (`resolve_trace`: this computer's run, listed for the run, inside `traces/`, no links
or reparse points) and goes into the zip's `recordings/` folder. Traces are not in the manifest, so no size or
hash check applies to them. Traces still never go to the shared output folder.
Text masking cannot remove sensitive data from screenshot pixels. Tag cases with sensitive screens
`no_screenshots` unless the project sets `screenshots_on_failure: false`. Both settings leave trace retention intact.

## Saved sign-ins

A [saved sign-in](framework.md#saved-sign-ins) is an app's Playwright storage state: its cookies, local storage
and IndexedDB, which hold live session tokens. Anyone with the file is signed in as the test user until the
session ends, so it is a secret.

| Rule | Why |
|---|---|
| Stored only in `sign-ins/<environment>/<app>-<address hash>.json` in the [session folder](framework.md#session-folder): the work folder by default | The work folder is local and outside git and synced folders; the output folder is shared |
| Created readable by the current user only (mode `0600` on POSIX; the session folder's ACL on Windows, which is the user's own for the work folder) | Other accounts on the machine cannot copy the session |
| Written atomically, never through a link or reparse point anywhere below the session folder; read only from a regular file with one name, of at most 20 MB, checked again after it is opened | A planted link or second hard link cannot redirect the write or the read, or put one environment's sign-in in another's place |
| Deleted after a failed check only while it still holds what the case read | A sign-in another worker saved meanwhile stays |
| Never published, put in a report or the history database, or backed up | Only this machine's runs can use it |
| Deleted when it stops working | A dead session is not kept around |

Delete `sign-ins/` in the session folder to sign every app out, for example after the test user's password
changes. With `session_folder: project`, the sessions sit in the project's git-ignored `.sessions/` folder:
copying, zipping or syncing the project folder copies them too, and Setup warns when that folder is in OneDrive
or on a network share. The framework writes `.sessions/.gitignore` (`*`) before anything else, so `git add -A`
never picks them up.
Trace files can hold the same cookies; see [Traces and screenshots](#traces-and-screenshots).

## Sign-in profile

The [sign-in profile](framework.md#sign-in-profile) is a browser user-data folder holding the sessions of every
app a person signed into, so it is a secret like a saved sign-in, and more: it can also hold saved passwords and
autofill data if the person lets the browser keep them.

- It lives in the session folder, never the output folder, and is never published, reported or backed up.
- `sta-fw-cookies.json` inside the profile folder holds the open sign-in browser's cookies, including session
  cookies the browser itself drops on close. It is written atomically, never through a link leading out of the
  session folder, readable by the current user only on POSIX, and deleted with the profile folder.
- A run copies its storage state into the run's local files folder (mode `0600` on POSIX, never through a link
  leading out of that folder) and deletes the copy when the run ends, also after a Stop. Only a run whose
  starting process is itself killed can leave the copy behind in that run's folder.
- Delete `browser-profile/` in the session folder to sign every app out of it.

## My browser

[My browser](framework.md#my-browser) runs cases in the person's own browser profile, with all their sessions.

- It connects only through the Playwright Extension, which the person installs in that profile and approves for
  each connection. The browser's remote-debugging port is not used: while it is open, any program on the
  computer can drive the browser, with all of the person's sessions, without asking.
- The run controls only the tabs it opens, in its own tab group, and any tab the person picks when approving
  the connection. It closes only the tabs its cases opened.
- It never starts the browser. A browser started by the run would be one of the run's processes, and the run's
  end would end it with all of the person's tabs.
- The trace records every tab attached to the run, including a tab the person picked on the connect page even
  when the case never uses it, with cookies and tokens of the person's own sessions. Traces stay in the local
  work folder like all traces; use `traces: all` only when needed.
- A failed step's screenshot shows the case's tab, which can show the person's own account. Like every failure
  screenshot it is published with the run unless the case is tagged `no_screenshots` or the project sets
  `screenshots_on_failure: false`. Review run warns about traces and screenshots when My browser is chosen.
- Nothing from the person's context is saved: no saved sign-in, no storage state file.

## Cases that wait for a person

- The framework never solves a captcha, a browser check, a code or a passkey prompt in code. A person finishes it
  in the visible browser. Codes never pass through the dashboard.
- The waiting files (`waiting/<key>.json`, `.png` and `.answer`) stay in the run's local files folder and are
  removed when the wait ends, and by the run's end after a Stop. The screenshot can show a sign-in page, so it is
  never published, and it is not taken for a case tagged `no_screenshots` or when the project sets
  `screenshots_on_failure: false`. The dashboard shows it only to its own loopback origin, behind the
  [request guard](#dashboard-requests).
- Continue and Fail write only `continue` or `fail` to a file whose name the dashboard builds from a validated
  16-hex-digit key. Each wait has a random key of its own, so an answer meant for an earlier wait of the same
  case finds nothing to answer, and the first answer counts. The case reads nothing else from that file.

## Published runs and History

- Published `run.json` and `report.html` include case and step titles, masked errors, the machine name and the
  operating-system user name. Published files can include accepted step screenshots. The optional Allure
  export carries case and step data and omits the OS-user field.
- In the published copy, matching absolute paths become `[path removed]` in run reasons, case failure messages
  and step errors. A variant ID containing a matching path becomes a unique `path-variant-<number>` for that case.
- A published screenshot must have a `.png` extension, ignoring case, and come from inside the run folder.
  The publisher checks the PNG signature and chunk checksums. It requires one 13-byte header chunk (`IHDR`) first,
  at least one nonempty image-data chunk (`IDAT`) and an empty end chunk (`IEND`) at the end of the file.
- The [Allure export](framework.md#allure-report) blocks network requests from report code and refuses outside
  scripts, stylesheets and images so opening the generated report sends nothing to a third party.
- Publishing refuses a dangling or linked database, a hard-linked publish lock, a link to another run folder,
  and a file whose identity changes during open. It reads from the verified descriptor and checks listed files
  against the manifest's sizes and hashes.
- Import checks the run schema, sizes, paths inside the run folder, and hashes. History shows imported data as
  escaped text.
- History uses the platform's file opener for `report.html`, Allure reports and traces. Source files must stay
  inside the run folder, with no links or reparse points on the path. History opens staged reports in place. For
  published reports it copies the report, plus screenshots for `report.html`, to a private temporary folder.
  It checks file sizes and hashes against the accepted manifest before opening the copy. History opens traces
  only from this machine's runs. Opening files locally keeps imported reports off the dashboard's origin.

## Why it is this way

- Recordings in a shared zip are opt-in and unticked at first: a developer sometimes needs one to see what
  happened, but a trace can replay a signed-in session, so sharing one must be a choice made each time.
- CI systems and vaults can set environment variables, which keep secrets out of git history.
- pytest prints argument values on failure. A plain string password can end up in the report.
- The app's UI and API exercise what users see and protect data through the app's own rules. Direct database
  access could corrupt data or bypass those rules.
- Keeping credentials out of app URLs keeps them out of logs and the dashboard. Keeping the live database on
  local storage protects SQLite's write-ahead log from sync conflicts.
- A remote-debugging port has no authentication, so My browser uses the extension, which asks the person to
  approve each connection.
- NiceGUI's Socket.IO server accepts arbitrary origins by default. The request guard protects both HTTP and the
  live connection so other sites cannot start or stop runs.
