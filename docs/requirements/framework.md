# Framework

## What it is

`st-automation-fw` tests web UIs and REST APIs, including workflows that cross apps. Engineers and QA turn agreed
scenarios into Python cases. Reusable actions, helpers and the template's agent guide support AI-assisted authoring.
Anyone on the team can select and run cases in the local dashboard without writing code. The team shares finished
results through the output folder.

One repo made from the package template is one client project. The dashboard title uses its configured name. Area
is the top of the case tree. Cases follow Area > Workflow > Scenario > Case, with selectable variants below
each parametrized case. The fixed hierarchy gives every project the same navigation.

| Term | Meaning | Example |
|---|---|---|
| Area | A group of related workflows | Sales |
| Workflow | A client business process in one area | Order to delivery |
| Scenario | One situation in the workflow | A paid order reaches the warehouse |
| Case | A check with specific data and an expected result | A paid order gets a shipment |
| Variant | The same case with different inputs, selectable on its own | Card or wallet |
| Step | One recorded action or check in a case | Check that the order is marked paid |

Split workflows that grow too large. A workflow belongs to one area and can appear in any number of suites.

The scope excludes shared servers, accounts or roles, remote live viewing, built-in schedules and CI pipelines.
Case code and configuration own the case list and metadata. The dashboard does not edit them. There is no case
import or result write-back for Jira, TestRail or Excel. Mobile and desktop automation, visual comparison and
load testing are outside the scope.

## Package

The typed package lives in `src/sta_fw/`, includes `py.typed`, uses `uv_build`, and requires Python 3.15 or later.
Import `App`, `AppConfigError`, `Secret`, `MissingSecretError`, `secret`, `step`, `eventually`,
`EventuallyTimeoutError` and `__version__` from `sta_fw`. Installation registers `sta_fw.plugin` through the
`pytest11` entry point. The plugin adds `sta-fw <version>` to pytest's report header.

## Project configuration

`sta_fw.config.load_project` reads UTF-8 YAML from the project folder. A file must contain a mapping.

| `automation.yaml` setting | Default and rule |
|---|---|
| `name` | Required. One line, 1 to 60 characters |
| `output_folder`, `work_folder` | See [Folders](#folders) for defaults and overrides |
| `default_environment` | First environment in filename order. Pytest and the dashboard use this default |
| `parallel_limit` | `4`. Accepts 1 to 32 workers |
| `tags` | `smoke`, `regression`, `p1`, `p2`, `p3` and the reserved tags `read_only` and `no_screenshots` |
| `references` | `jira` |
| `eventually_within`, `eventually_every` | `60s` and `2s` |
| `screenshots_on_failure` | `true`. See [Steps](#steps) |
| `traces` | `failed`. Also accepts `all`. See [Traces and screenshots](security.md#traces-and-screenshots) |
| `case_timeout` | `15m`. See [Case time limit](#case-time-limit) |
| `allure_report` | `true`. See [Allure report](#allure-report) |
| `show_browser` | `true`. Runs show the browser windows. See [Visible browser](#visible-browser) |
| `retry_failed_cases` | `false`. When it is on and a dashboard run ends as failed, the dashboard runs its failed cases once more as a run of their own; a case that passes then is shown in History as one whose problem may come and go. Off by default because a second run can create an order or ticket twice, or lock an account by trying a wrong password again. A run in your own browser, a stopped or interrupted run and a retry are never retried, nor is a case a person already dealt with (it needed a person, a person failed it, or no one finished it in time). Review run has the checkbox "If tests fail, run them once more to see if they fail again", unticked unless this is `true`, with the note "Tests that create orders or other records will create them again." |
| `flash_browser_window` | `true`. On Windows, flashes the browser's taskbar button when a case waits for a person. See [Sign-ins that need a person](#sign-ins-that-need-a-person) |
| `browser_mode` | `clean`. Also accepts `sign_in_profile` and `my_browser`. See [Browser modes](#browser-modes) |
| `session_folder` | `work`. Also accepts `project`. Where saved sign-ins and the sign-in profile live. See [Browser modes](#browser-modes) |
| `my_browser` | `msedge`. Also accepts `chrome`. The browser that My browser connects to |
| `my_browser_profile` | `Default`. The browser profile folder that My browser connects to, such as `Profile 1` |

Tag names and reference keys each have a one-line meaning of 1 to 200 characters. An explicit tag list still
includes the reserved tags. See [Markers and the catalogue](#markers-and-the-catalogue) for reserved marker
names. Durations use a positive integer followed by `s`, `m` or `h`.

| `environments/<env>.yaml` setting | Default and rule |
|---|---|
| `production` | `false`. The [production guard](security.md#access-to-apps) applies when it is `true` |
| `apps` | Lists exactly the apps discovered under `apps/`. An error names missing or extra apps |
| `ui_url`, `api_url` per app | Optional HTTP or HTTPS URL with a host. No user name, password, query or fragment |
| `timeout_ms` per app | `10000`. Accepts 1 to 120,000 ms for browser actions, navigation, app assertions and HTTP requests |
| `secrets` per app | Empty by default. See [Secrets](security.md#secrets) for the name rules |

At least one environment file with a lowercase `.yaml` suffix is required. App and environment keys use the
same plain-name rule as [areas and workflows](#markers-and-the-catalogue). App discovery skips folders whose
names start with `.` or `_`. Unknown or duplicate keys are invalid. Errors name the file and omit the offending
text. When the parser supplies a location, the YAML error also gives its line and column.

## Folders

`sta_fw.folders` uses these defaults.

| Folder | Default |
|---|---|
| Output root | `<Documents>/sta-fw` |
| Project output | `<output root>/<project>`, where `<project>` is the safe folder name derived from the project name |
| Work | `<local app data>/sta-fw/<project>` |

| Platform | Documents | Local app data |
|---|---|---|
| Windows | Documents known folder (possibly in OneDrive) or `~/Documents` | `%LOCALAPPDATA%` or Local App Data known folder |
| Linux | `XDG_DOCUMENTS_DIR` in `user-dirs.dirs` or `~/Documents` | `$XDG_STATE_HOME` or `~/.local/state` |
| macOS | `~/Documents` | `~/Library/Application Support` |

The output root can be local, in OneDrive or on a share. Keep the work folder local and outside synced storage.

- In priority order, folder overrides come from `STA_FW_OUTPUT_FOLDER` and `STA_FW_WORK_FOLDER` in the process
  environment, the same names in the project's `.env`, then the `automation.yaml` settings.
- Folder paths expand `${VAR}` with or without a leading `~`. For example, `${RUNS_ROOT}/runs` works when
  `RUNS_ROOT` is absolute. In `~/${RUNS_DIR}`, the `~` expands to the home folder and only the suffix undergoes
  variable expansion. Windows variable names are case-insensitive. An unset variable fails with its name.
- The framework resolves the work folder and output root once on the current platform. This follows links and
  junctions above them, such as the `/tmp` link on macOS. It retains the input path for a UNC network path or
  when resolution fails. At and below the resolved folders it refuses links, reparse points and second hard links.

`folder_problems` marks each problem with the folder it blocks.

| Problem | Blocks |
|---|---|
| Work folder in OneDrive or on a detected network share | Work |
| Work and output overlap | Both |
| Either folder is inside the project or a Git working tree | The affected folder |
| `<work>/runs` is a link or reparse point | Work |
| The work database belongs to another project | Work |

The work folder must be on a local disk.

| Platform | Network-share check |
|---|---|
| Windows | Checks UNC paths and checks the resolved drive for a remote drive type |
| Linux | Checks the mount's filesystem type |
| macOS | Folder checks do not detect network mounts |

Git detection starts at the nearest existing parent. It looks for a `.git` folder with `HEAD` or a `.git` file
starting with `gitdir: `, including the space.

Two project names can map to one folder name, for example `Acme QA` and `Acme-QA`. The database records the exact
name. A conflict gives this message, where `X` is the owner and `Y` is the requesting project.

```text
The work folder's database belongs to project 'X', not 'Y'; rename the project, or set work_folder and output_folder for one of them
```

## Running a project with pytest

- When the pytest root contains `automation.yaml`, the plugin loads the project at startup. It resolves the work
  and output folders except for `--collect-only`. Bad configuration is a usage error.
- A plain pytest run uses neither `--record` nor `--run-id`. It skips SQLite recording and the database ownership
  check. Steps, screenshots and traces can still occur.
- `--env` overrides the project's default environment. The report header shows the choice. The plugin sets the
  declared secrets in the process environment after collection. See [Security](security.md).
- `automation.yaml`, `environments/` and its files, `data/` and each app's `actions.py` must resolve inside the
  project. This prevents links from pulling in outside files. An unreadable file is a configuration error.
- With `production: true`, every case left after `--selection`, `-k` and `-m` needs `read_only`. Before any fixture
  runs, the plugin refuses the run and names any cases missing the tag. `--collect-only` is allowed.

## Markers and the catalogue

`sta_fw.markers` requires cases in `workflows/<area>/<workflow>/test_<scenario>.py`. The area and workflow use
plain names. A plain name, such as `order_entry`, has 1 to 40 lowercase letters, digits or underscores and
starts with a letter. The scenario matches `^[A-Za-z0-9_]{1,100}$`.

| Marker | Rules |
|---|---|
| `case_id("ABC-1")` | One per case, unique in the project. Matches `^[A-Z][A-Z0-9]*-[0-9]+$`. Up to 32 characters |
| `ref(key=value, ...)` | Keys from `references:`. A value is a string or a non-empty list or tuple of strings |
| Tags | Come from `tags:` and take no arguments |
| `serial("key", order=n)` | Allows one key and an optional positive order unique within the key |
| `timeout(seconds)` | Overrides the [case time limit](#case-time-limit) |

- Parametrized variants of one case share its ID. The plugin checks uniqueness across collected cases.
- Each reference string is one line and 1 to 100 characters.
- File-level `pytestmark` tags and references apply to every case in the file. They combine with case-level
  markers. A case can have several reference keys and values. Area and workflow already provide folder filters.
- Tags cannot use framework, pytest or bundled plugin markers such as `serial`, `skip`, `timeout` or `anyio`.
  A marker that is neither a tag nor registered by pytest or a plugin is an unknown tag.
- One usage error reports all distinct problems, one per line. Each line identifies the case with its file and line.
  If pytest hits a collection error, that error takes precedence.
- App folders cannot use the name of a pytest or bundled plugin fixture, for example `page`, `request` or `tmp_path`.

Catalogue entries contain these fields.

- Case and variant IDs, node ID, area and workflow.
- Titles for the area, workflow, scenario and case. The sources are the area's and workflow's `__init__.py`, the
  test module and the test function, respectively. The first nonempty docstring line is stripped and limited to
  200 characters. Area, workflow and scenario titles drop a final period and keep an ellipsis. For example,
  "Accounts." shows as "Accounts". Case titles keep their punctuation. Without a title line, the framework replaces
  underscores with spaces, trims the name, capitalizes the first character and uses the same limit. It drops
  `test_` from scenario and case names first.
- Tags, references, serial key and order, and [declared apps](#apps).
- File and line from pytest's location, which points to the case's first decorator.

Every process uses the same sort. Cases with a serial order come first, by that order. Ties and cases without an order
sort by file, line and collection position. The plugin reapplies this sort after `-k`, `-m` and pytest's fixture
reordering.

## Catalogue in a child process

`sta_fw.catalogue.collect_catalogue` runs
`python -B -m pytest --collect-only -q -s -p no:cacheprovider -o addopts=` from the project.

- `-c` selects the project's pytest config using pytest's loaders and precedence within the project folder, or an
  empty config if none exists. Parent settings cannot take over. Clearing `addopts` keeps run options such as
  a JUnit report from writing during collection.
- `--sta-fw-catalogue` writes the catalogue JSON and refuses destinations inside the project.
- `child_environment` uses `sta_fw.config.CHILD_ENV_ALLOWLIST`. It includes `PATH`, `PATHEXT`, `SYSTEMROOT`,
  `SYSTEMDRIVE`, `WINDIR`, `COMSPEC`, `TEMP`, `TMP`, `TMPDIR`, `HOME`, `USERPROFILE`, `APPDATA`,
  `LOCALAPPDATA`, `LANG`, `LC_ALL`, `XDG_CACHE_HOME` and `XDG_DATA_HOME`. The child also gets `PYTHONUTF8=1`.
- By default, the parent waits up to 60 s and keeps the last 65,536 bytes of output. It accepts catalogue JSON
  up to 5,000,000 bytes when it reads the file. On timeout, it tries to end the process tree.
- Failure raises `CatalogueError`, so the caller keeps its previous catalogue. A project with no cases returns an
  empty catalogue.
- The action catalogue reads app and action docstrings in a child process with the same default time and output
  limits. Its UTF-8 listing is limited to 5,000,000 bytes.

## Process trees

`sta_fw.processes.ProcessTree` makes the collector and the run starter responsible for the whole pytest process tree.

| Platform | Behavior |
|---|---|
| Windows | The child starts suspended and joins a Job Object. Ending or closing the job ends every process in it |
| Linux and macOS | The child gets its own session. On normal exit, the framework signals the remaining process group |

- On Windows, joining the job before running keeps grandchildren from escaping.
- On Linux and macOS, ending the tree stops and then kills the root and descendants found by parent process ID.
  Killing the process group alone would miss the browsers that Playwright starts in their own sessions.
- See [Child processes](security.md#child-processes) for process identity checks and retries after a stop attempt.

## Scheduling

- Each case with a serial key gets `xdist_group(<key>)`, including cases left to run by
  `--continue-on-collection-errors`. One worker runs the key's cases in catalogue order. Cases cannot set their own
  `xdist_group`.
- A serial key occupies one worker. Other workers can run unrelated cases at the same time. Worker assignment
  outside a serial key is unspecified.
- Under xdist, the plugin changes `--dist load` to `loadgroup`. Modes other than `load` and `loadgroup` cause a usage
  error.

## Case time limit

`sta_fw.case_timeout` uses the project setting `case_timeout` or the case's
`@pytest.mark.timeout(seconds)`.

- Setup and the case body share one deadline. Teardown always runs and gets the full limit, even if the case passes
  close to its deadline. A timeout during disarming leaves the phase's outcome intact.
- The clock stands still while the case [waits for a person](#sign-ins-that-need-a-person). Waiting
  shifts the shared deadline by the time waited; other xdist workers keep running.
- A timeout gives `Case timed out after <limit>`. It is an error in setup and a failure in the case body.
  If the limit cannot start, the phase fails with `The case time limit could not be started (<ExceptionType>)`.
- The framework raises pytest's fail outcome (`BaseException`) in the case's thread. It uses a signal on a
  non-Windows main thread with working signal APIs. Otherwise, it uses an asynchronous exception, including
  when arming the signal raises an ordinary exception. It restores the client's `ITIMER_REAL` timer after use.
  `except Exception` and `eventually()` cannot swallow the timeout.
- A timeout in a fixture becomes that fixture's result. For example, a timed-out session fixture fails every case
  that uses it with the same message. Other cases run normally.
- On every platform, including when a POSIX signal is active, the worker checks whether the case remains stuck in
  native code 30 s after the timeout. The worker records the phase where it was stuck (setup or teardown counts as
  "error"), leaves a marker in the run's files folder and exits. It exits within 5 s even if recording hangs.
- The framework neither writes nor reads the marker through a link or reparse point. If xdist retries the case, the
  marker makes it fail immediately without running or replacing the record.

The framework handles timeouts itself because pytest-timeout can only end the worker on Windows, which makes xdist
run the case again. The deadline catches hangs outside individual browser, HTTP and polling operations. The
external runner sets any deadline for the whole job.

## Apps

An app is a website or REST API the case uses. Each `apps/<app>/actions.py` defines one `sta_fw.App` subclass.
Its actions are reusable methods, such as `shop.place_order()`. The plugin exposes each app as a fixture with
the app's name. For example, a case that takes `shop` gets a fresh `Shop` for that case.

| App member | Purpose |
|---|---|
| `name` | The app's name |
| `config` | The app's environment entry |
| `page` | Creates a page in a fresh browser context with `ui_url` as the base URL on first use |
| `api` | Opens an `httpx.Client` on `api_url` on first use |
| `expect` | Playwright's `expect` with the app's `timeout_ms` |
| `secret(name)` | Reads only names in the app's `secrets:` list |
| `use_saved_sign_in(signed_in, url="/")` | Loads the app's [saved sign-in](#saved-sign-ins), opens `url` and returns `True` once `signed_in` shows |
| `wait_until_signed_in(signed_in, within=20s)` | Waits for `signed_in`, [hands the browser to a person](#sign-ins-that-need-a-person) when blocked, then saves the sign-in |

- Each run uses one browser engine and records it in history. Choose it in pytest with
  `--browser chromium|firefox|webkit` or through `RunRequest.browser`. Chromium is the default and is the engine
  used by the dashboard and `sta-fw run`. Pytest's `--headed` opens a visible browser; see
  [Visible browser](#visible-browser).
- Each worker starts its browser on first page use and closes it at session end. API-only cases need no browser.
  Separate app contexts keep cookies and sign-ins apart. Missing `ui_url` or `api_url` fails on access and names
  the app and environment. The framework closes contexts and clients after each case, including failures.
- An app fixture anywhere in the case's fixture closure declares that app, even through another fixture. The
  Cases app filter and pre-run checks use declared apps. A finished case records only apps whose page or API
  client opened. An interrupted case can retain its declarations.
- The project root goes first on `sys.path`. The plugin rejects an `actions.py` that resolves to another file, such
  as when another `apps` package shadows the project's. An import error is a usage error that names the file and
  exception type and omits the exception message.

## Browser modes

The browser mode decides which browser the cases use and where their sign-ins come from.

| Mode | `browser_mode` | Browser the cases use | Sign-ins come from | Cases at a time |
|---|---|---|---|---|
| Clean browser (default) | `clean` | A fresh browser per worker, a new context per app in each case | [Saved sign-ins](#saved-sign-ins); otherwise the app signs in | The parallel limit |
| Sign-in profile | `sign_in_profile` | The same | A long-lived browser profile that a person signs into from the dashboard | The parallel limit |
| My browser | `my_browser` | The person's own Edge or Chrome, through the Playwright Extension | Whatever the person is signed into there | One |

| Where | How to choose | Default |
|---|---|---|
| Project | `browser_mode` in `automation.yaml` | `clean` |
| Suite | `browser_mode` in the suite file | The project setting |
| Dashboard | "Browser" in Review run, for that run | The suite, then the project setting |
| `sta-fw run` | `--browser-mode clean`, `sign_in_profile` or `my_browser`, for that run | The suite, then the project setting |
| pytest | `--browser-mode` | The project setting |

The most specific choice wins. History stores it in `runs.browser_mode`. Publishing and importing omit it.

### Session folder

`session_folder` sets where saved sign-ins (`sign-ins/`) and the sign-in profile (`browser-profile/`) live. Both
hold live sessions; see [Sign-in sessions](security.md#saved-sign-ins).

| `session_folder` | Folder | Survives | Lost when |
|---|---|---|---|
| `work` (default) | The work folder | Replacing the project folder | The work folder is deleted, or on another computer |
| `project` | `.sessions/` in the project folder | Resetting the work folder | The project folder is replaced without its `.sessions/` folder |

Before writing into the session folder, the framework checks it:

- The session folder, `browser-profile/` and `sign-ins/` must not be links or junctions, so the sessions cannot
  be sent to another folder.
- A `.sessions/` folder must not be inside the output folder. A run refuses with "The session folder could not be
  prepared: The session folder must not be inside the output folder".
- `.sessions/` is created readable by the current user only on POSIX, and gets a `.gitignore` containing exactly
  `*` (rewritten when it holds anything else), so git ignores the folder also in projects made before the
  template listed it. On Windows, `.sessions/` and `browser-profile/` are created for the current user and
  administrators only (Python's `mkdir` with mode `0o700`).

Setup warns when `session_folder` is `project` and the project folder is in OneDrive or on a Windows or Linux
network share, because the sessions would be copied there with it. It does not recognise network shares on
macOS.

### Sign-in profile

- The profile is a browser user-data folder, `browser-profile/` in the session folder. On Windows it opens in
  Edge; elsewhere in Playwright's Chromium.
- **Open sign-in browser** on the dashboard opens it visibly with a tab per app of the chosen environment. The
  person signs into each app and closes the window. The profile keeps the sessions for later runs.
- A browser drops session cookies (cookies without an expiry) when it closes, and many apps sign in with them.
  The sign-in browser first puts back the unexpired cookies from `sta-fw-cookies.json` that the profile lost,
  before any app loads. While it is open, it copies its cookies every 2 s into `sta-fw-cookies.json` in the
  profile folder, writing only when they changed. Local storage and IndexedDB stay in the profile itself; reading
  them would open a tab for every app without one, in front of the person while they sign in.
- At run start, after the run's lock is taken (a second process given the same run id is refused first), the
  run's first process opens the profile hidden, puts back the same cookies, and opens each app's origin once, so
  the app's local storage and IndexedDB are included. The browser answers every request itself with an empty
  page, with JavaScript off and service workers blocked: no request reaches an app before the run's selection is
  checked, so a refused run changes nothing in a production app, and no cookie is replaced. It copies the
  profile's storage state into the run's files folder.
  The cookies put back are those in `sta-fw-cookies.json` that the profile lacks and that have not expired; what
  the profile has wins, and a cookie the browser refuses is skipped without keeping out the others.
  Every case context starts from that copy, so cases stay apart from each other and from the profile. The copy is
  deleted when the run ends, also after a Stop.
- `browser-profile.lock` next to the profile is held while the sign-in browser is open and while a run copies
  the profile. A run refuses to start with "The sign-in browser is open; close it before starting a run with the
  Sign-in profile". **Open sign-in browser** while a run copies the profile says "The sign-in profile is in use
  by a run or another sign-in browser". A run with no profile yet refuses with "No sign-in profile yet; open the sign-in browser on
  the dashboard and sign in first".
- An expired session behaves as a signed-out browser: the app signs in, and a step that needs a person is
  [handed to one](#sign-ins-that-need-a-person). `use_saved_sign_in` only opens `url` and checks `signed_in`;
  nothing is saved back into the profile.

### My browser

- The run connects with `chromium.connect_over_cdp("extension://<my_browser>/<my_browser_profile>")`. The
  [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)
  must be installed in that profile, and the person approves the connection in the browser. The connect waits up
  to 5 minutes for that, since the person first has to notice the connect tab.
- The browser must already be open. A run never starts it: a browser started by the run would end with the run,
  with every tab the person opened meanwhile. A case that finds it closed fails with "Open Edge first: My browser
  uses the Edge you already have open"; the next case tries again. Playwright opens the connect page by starting
  the browser's program, which hands the page to the open browser; if the person closes the browser in the
  moment between the check and the connect, that program becomes a new browser that ends with the run.
- The run's tabs open in a tab group titled "Automation: <project name>". The person's own tabs, including a tab
  they pick when approving the connection, and the browser stay open when the run ends.
- Cases share the person's browser context, and with it their sessions, so the run uses one worker whatever the
  parallel limit, and the browser is always shown. Review run says why. pytest refuses more than one worker with
  this mode, counted as pytest-xdist starts them: `-n` after `--maxprocesses`, and each `--tx` spec such as
  `2*popen`, while `--dist` is not `no`.
- Each app sets its `timeout_ms` on its own pages, not on the shared context.
- A case closes only its own tabs when it ends: the tabs its apps opened, and the tabs those opened, decided when
  each tab opens. A tab the person opens, and a popup from one of the person's tabs, stay, also after its opener
  closes. The case never closes, saves or replaces the context, and saved sign-ins are not used.
- A Stop ends the run's processes without closing tabs, so the tabs of the case that was running stay open.
- A tab an app action opens itself with `context.new_page()` has no opener and is not one the case opened through
  its app, so the case leaves it open. Open further pages from the case's page (a link or `window.open`) instead.
- One context records one trace at a time, so the first app a case opens records the case's trace; it covers the
  case's other apps too.
- The context has no base URL, so `BasePage.open` and `use_saved_sign_in` navigate to the address made absolute
  from the app's `ui_url`. Project code that calls `page.goto` itself needs a full address in this mode
  (`app.address("/orders")`).
- A failed connect fails the first case with how to install and approve the extension; later cases fail at
  once with the same message. My browser needs `--browser chromium`.
- Traces and screenshots record the person's own browser; see
  [My browser](security.md#my-browser).

## Visible browser

Runs show the browser windows by default, so a person can see a run and finish a sign-in step in it.

| Where | How to choose | Default |
|---|---|---|
| Project | `show_browser` in `automation.yaml` | `true` |
| Dashboard | "Show the browser while cases run" in Review run, for that run | The project setting |
| `sta-fw run` | `--show-browser` or `--hide-browser`, for that run | The project setting |
| pytest | `--headed` | Hidden |

- The dashboard and `sta-fw run` pass `--headed` to pytest for a visible run. History stores the choice in
  `runs.browser_visible`: `1` visible, `0` hidden, NULL when unknown.
  Publishing and importing omit it.
- Windows and macOS can always show a browser. On Linux a window needs `DISPLAY` or `WAYLAND_DISPLAY`. Without
  either, a visible run falls back to hidden and says so: the Review run summary, the `sta-fw run` output and a
  plain pytest run each print "No display was found (DISPLAY or WAYLAND_DISPLAY), so the browser stays hidden in
  this run and a sign-in that needs a person fails". Setup shows a "Visible browser" warning.
- A visible run is how the framework knows a person may be present. A hidden run never waits for one.

## Saved sign-ins

`App.wait_until_signed_in` saves the app's Playwright storage state (cookies, local storage and IndexedDB) once
the signed-in condition holds. `App.use_saved_sign_in` loads it into the app's browser in a later case or run.

```mermaid
flowchart LR
    A[sign_in action] --> B{use_saved_sign_in}
    B -- signed in --> Z[case goes on]
    B -- none, or expired --> C[fill the sign-in form]
    C --> D{wait_until_signed_in}
    D -- signed in --> S[save the sign-in] --> Z
    D -- blocked --> P[hand to a person]
```

| Rule | Detail |
|---|---|
| Where | `sign-ins/<environment>/<app>-<address hash>.json` in the [session folder](#session-folder), never the output folder. The address hash is the first 12 hex characters of the SHA-256 of the app's `ui_url`, so a sign-in saved for one address is never offered to another |
| Who reads it | Only the app's own code, through `use_saved_sign_in`. A case that tests the sign-in page itself gets a signed-out browser unless the app loads it |
| When it expires | `signed_in` does not show within 10 s of opening `url`. The file is deleted and the browser is signed out, so the action signs in again |
| Size | Files over 20 MB, links and reparse points are ignored |

Saved sign-ins are used only in the Clean browser mode. It is a secret: see
[Saved sign-ins](security.md#saved-sign-ins).

## Sign-ins that need a person

`App.wait_until_signed_in(signed_in, within=20s)` polls every 0.5 s until `signed_in` shows. It hands the browser
to a person when a blocker stays on the page for two polls in a row, or when `within` passes (an unknown blocker).
The framework never solves a blocker in code.

| Known blocker | How it is spotted |
|---|---|
| Captcha | A frame from Cloudflare Turnstile, hCaptcha, reCAPTCHA or Arkose |
| Browser check | A Cloudflare-style title such as "Just a moment" or text such as "Verify you are human" |
| Passkey or security key | The page called `navigator.credentials.get` or `create` with `publicKey`, other than a conditional (autofill) request, which still lets a password sign in. A watcher added to every app browser notes the call and lets it go on |
| One-time code | A visible field with `autocomplete="one-time-code"` or a code-like name or label, or text such as "Enter the code we sent" |

```mermaid
sequenceDiagram
    participant Case
    participant Files as Run files (work folder)
    participant Dashboard
    participant Person
    Case->>Case: pause the case time limit
    Case->>Files: waiting/<key>.json and .png
    Case->>Person: desktop notification, app's tab selected
    Dashboard->>Files: poll every 1 s
    Dashboard->>Person: notice on every page
    Person->>Case: finishes the step in the browser
    Person-->>Dashboard: or Continue / Fail this case
    Dashboard->>Files: waiting/<key>.answer
    Case->>Files: remove the waiting files
    Case->>Case: restart the time limit
```

| Run | What happens |
|---|---|
| Hidden browser | The case fails at once with `Needs a person: <blocker>. Run with a visible browser to finish it yourself` |
| Visible browser | The case waits. It goes on when `signed_in` shows (the sign-in is saved) or the person selects Continue (nothing is saved) |
| Fail this case | The case fails with `Failed by a person while it waited: <blocker>` |
| Nobody answers | After 30 minutes the case fails with `No one finished this within 30m: <blocker>` |

- While a case waits, its [time limit](#case-time-limit) stands still and other workers keep running.
- `<run files>/waiting/<key>.json` names the case, variant, title, app, blocker and start time, masked. `<key>.png`
  is a screenshot of the page, left out for a case tagged `no_screenshots` or when `screenshots_on_failure` is
  `false`. The dashboard writes `<key>.answer` (`continue` or `fail`) whole, by a hard link to a finished
  temporary file; the first answer counts. The case removes
  all three when the wait ends, and the run's end removes what a Stop left. `<key>` is 16 random hex digits, new
  for each wait.
- The desktop notification uses only tools the system already has: a PowerShell `NotifyIcon` balloon on Windows,
  `osascript` on macOS and `notify-send` on Linux when it is installed. It is skipped otherwise. The text reaches
  PowerShell and `osascript` through environment variables, never through the command line.
- `page.bring_to_front()` selects the app's tab in its browser. Windows does not let it raise the browser above
  another app's window (checked on Windows 11 with Edge), so the notification and the dashboard notice tell the
  person where to look.
- On Windows, with `flash_browser_window: true` (the default), the browser's taskbar button also flashes until
  the person switches to it. The case puts a random mark ("Waiting for you 3f9a1c") in front of the page title,
  flashes each visible window whose title holds the mark (`EnumWindows` and `FlashWindowEx` through ctypes, in
  the case's own process), and puts the title back, unless the page changed it meanwhile. It looks for the
  window for up to 5 s, waiting through the page so the case's Playwright handlers keep running; when none is
  found the case waits as before.
- `sta-fw run` prints `<case> waits for you: <blocker>. Finish it in the browser window, or answer it on the
  dashboard` once per wait.

| Not built yet | Note |
|---|---|
| Automated TOTP codes | Generate the code from a secret seed in the app's `secrets:` |
| Emailed codes | Read the code from a test mailbox |
| Virtual passkeys | Playwright `context.credentials` with a stored test credential |

## Suites and selection

`sta_fw.selection` loads suites from `suites/<name>.yaml`, where the filename uses a plain name. Each suite has a
one-line `name` of 1 to 100 characters, a non-empty `include` list and an optional `exclude` list. Unknown keys are
invalid.

| Include or exclude entry | What it matches |
|---|---|
| `area`, `area/workflow` or `area/workflow/scenario` | A case within the path |
| `{case: ABC-1}` | The case ID |
| `{tag: name}` | A tag from `tags:` |
| `{ref: {key: value}}` | One reference key from `references:` and one string value |

- The scenario is the filename without `test_` and `.py`. See the [scenario naming rule](#markers-and-the-catalogue).
- Path entries match catalogue fields without opening filesystem paths. Absolute paths and `..` fail validation.
- `load_suites` returns no suites if `suites/` is absent. It checks the folder and each file with `resolve_inside`.
  Paths and symlinks leading outside their allowed folder cause a configuration error.
- `resolve_suite` checks every include and exclude against the catalogue. It fails and names any entry that matches
  no case. It returns the `(case_id, variant_id)` pairs in catalogue order, keeping cases that match any include
  and no exclude. An empty result fails.

A selection file is an atomically written UTF-8 JSON list of at least one object, up to 5,000,000 bytes.
For example, `[{"case_id": "ABC-1", "variant_id": ""}]` selects the case without variants. Both values must be
strings. Extra or duplicate keys and duplicate pairs are refused.

- In pytest, use `--selection=FILE` to run only the listed pairs. Pytest treats a separate filename as a test path,
  so the plugin rejects the space form with `Write the selection option as --selection=FILE`.
- The plugin validates markers and builds the catalogue for all collected cases before applying the selection.
  A pair that matches zero or multiple collected cases is a usage error. The plugin reports omitted cases to
  pytest as deselected.
- The option is a usage error outside a project or when collection has errors.
- Messages omit raw file contents. They only show variant IDs of up to 100 printable characters on one line.
  Otherwise they say "variant id not shown".

## Waiting

`sta_fw.eventually` polls a check, for example `eventually(check, within="2m", every="2s")`. It returns the first
truthy value that the check returns without raising.

- When time runs out, `EventuallyTimeoutError` gives the attempt count and the last value or error.
  The final sleep is shortened to the deadline, when one last attempt runs.
- `eventually_every` cannot exceed `eventually_within`. If `every` is omitted, it defaults to `eventually_every`
  capped at `within`, which defaults to `eventually_within`.
- Only `eventually()` uses tenacity's `Retrying`. It accepts an injected clock and sleep function.
  It retries falsey results and ordinary exceptions. `KeyboardInterrupt`, `SystemExit` and pytest failure
  outcomes propagate.

## Test data

- The `data` fixture, for example `data("customers")`, reads a mapping or list from `data/<env>/<name>.yaml`.
  The name must be plain. The resolved file must stay inside `data/` and the resolved `data/<env>/` folder, so any link
  target stays within `data/`.
- The `fake` fixture provides a Faker instance with a random 32-bit seed per case. The case's `seed` user property
  and recorded result store it. Pytest shows it on failure. To replay a case, select it and pass `--seed N`.
  The option sets the seed to `N` for each selected case that uses `fake`.
- Faker values are realistic and can repeat. For example, different seeds can produce the same email. Include a
  unique part such as `fake.uuid4()` when uniqueness matters.

## Runs

- `sta_fw.runs` gives each project run except `--collect-only` an ID of the form
  `YYYYMMDDTHHMMSSZ_<machine>_<6 random lowercase letters or digits>`. The timestamp is a real date and time in UTC.
  The machine name uses letters, digits and hyphens and is at most 30 characters.
- `--run-id` accepts an ID in the same form. xdist workers use the controller's ID.
- Screenshots and traces live in `<work_folder>/runs/<YYYY-MM>/<run-id>/`. Work placement problems in
  [Folders](#folders) cause a usage error before the run writes anything.
- A parametrized variant ID that contains a known secret value causes a usage error that names the case.

## Steps

Use `sta_fw.step` inside a case, for example `with step("title"):`. It records order, one-line title (1 to 200
characters), UTC start and end, status and masked error. When the step ends, it records the attempt count of the
last `eventually()` call in that step.

| Status | Step | Case, after pytest applies xfail rules |
|---|---|---|
| `passed` | Block completes | No failure or skip |
| `failed` | Assertion, `expect`, `pytest.fail` or timeout | Body fails |
| `error` | Other exception | Setup or teardown fails |
| `skipped` | `pytest.skip` or `pytest.xfail` | Skip or expected failure |

- Nesting steps fails the case. Calling `step()` outside a case raises an exception.
- The case's exception propagates with a note if recording the step also fails. Each failed case phase has a
  masked error in the record.
- On a failed or errored step, the framework captures every open page of every app the case uses.
  It skips capture for `KeyboardInterrupt`, `SystemExit` and `pytest.exit()`, and when `screenshots_on_failure: false`
  is set or the case has the `no_screenshots` tag.
- A screenshot usually uses `artifacts/<case>[_<variant>_<hash>]_s<order>_<app>[-p<n>].png`. The `-p<n>` suffix
  appears only if the app has multiple pages. App names cannot contain that suffix.
- Saved traces usually use `traces/<case>[_<variant>_<hash>]_<app>.zip`. The framework stops tracing on every path.
  See [Traces and screenshots](security.md#traces-and-screenshots) for when it keeps a trace.
- A hash of the exact variant ID helps prevent filename clashes on case-insensitive file systems. If a nonempty
  variant has no usable characters, its part becomes `v<hash>`. To fit the 80-character filename limit, the framework
  can shorten the variant or shorten the stem and append a hash of the full name inputs.
- Files stay inside the run's files folder. The framework skips linked files or folders that lead outside.
- `sta_fw_step_started`, `sta_fw_step_finished` and `sta_fw_case_finished` use the item's own hook relay so each
  conftest sees only its cases. `sta_fw_case_finished` fires once per case after teardown. Ctrl-C or
  `pytest.exit()` during a case ends it without that hook.

## Local history

`sta_fw.database` and `sta_fw.recorder` keep recorded run history in `<work_folder>/automation.sqlite`.
It uses Python's standard-library `sqlite3` directly. History comes from framework runs, compatible SQLite backups
and published run files. The framework has no PostgreSQL import. See
[Running a project with pytest](#running-a-project-with-pytest) for which runs use SQLite.

- SQLite uses write-ahead log (WAL) mode. The framework creates and upgrades the database from numbered files in
  `sta_fw/schema/`.
  It runs each file with `executescript` in one `BEGIN IMMEDIATE` transaction with its `user_version`.
  A read-only check refuses a newer `user_version` before any writable open. The framework never writes to or
  checkpoints a database it refuses for that reason.

| Tables | Contents |
|---|---|
| `cases` | Current catalogue. See [Catalogue fields](#markers-and-the-catalogue). Includes a removal flag |
| `case_tags`, `case_refs`, `case_apps` | Current tags, references and declared apps |
| `runs` | Run ID, machine and OS user, settings, Git and framework versions, start, end, state, reason and counts |
| `results` | One row per selected variant per run. Stores status, start, end, failure phase and message, hierarchy, titles and seed |
| `result_tags`, `result_refs`, `result_apps`, `result_traces` | Tags, references, apps and saved traces for that run |
| `steps` | Order, title, start, end, status, attempt count, error and screenshot paths for each result |
| `project_owner` | Project ownership |

Historical results keep the hierarchy, titles, tags, references and apps from their own run. They still show under
that hierarchy if a case moves, is retagged, is removed or never existed in the importing checkout.

- `project_owner` records the exact name. The first project to open a database without an owner claims
  it. SQLite's `application_id` header holds a hash of the recorded owner name so backups of owned history
  carry it.
- `runs.browser_visible` holds `1` for a visible browser, `0` for a hidden one and NULL when unknown. See [Visible browser](#visible-browser).
- `runs.backup_note` holds a masked "Backup failed: ..." or "Backup skipped: ..." note. It is NULL
  when the backup succeeds or is not attempted. Publishing and importing omit it.
- Cases without variants use `''` as the variant ID. Timestamps use UTC ISO 8601. Undecodable characters in stored
  text use `\udcXX` escapes. See [Masking stored text](security.md#masking-stored-text) for masking coverage.
- The framework rejects a database file, sidecar or work-folder lock that is a link, reparse point or second hard
  link. A linked project output folder or backups folder is also refused.

### Recording a run

- At startup, `--record` writes a run row. It records the machine and OS user, the run settings (environment,
  parallel limit and browser) and the framework version. The selection column stores a readable label. The
  result rows identify the exact selected variants. It reads the Git commit and dirty flag with
  `git --no-optional-locks`.
- After successful collection and selection, the single process or worker `gw0` stores a "not run" result per
  selected case and inserts or updates the catalogue once per run. A recorded run can collect part of a project, so
  only a dashboard catalogue refresh can mark cases removed.
- `--run-id` attaches to an existing run, such as one created by the dashboard or `sta-fw run`. A read-only check
  confirms the run exists and is "running" before the database is upgraded.
- Workers record each case start, step start, step end and case finish as it happens. Finished case results include
  the captured screenshots and saved traces.
- Each write uses a short `BEGIN IMMEDIATE` transaction with a 10 s busy wait. If SQLite fails to write a case or
  step event, the recorder tries `fallback_<worker>.jsonl` in the run's files folder. The controller merges and
  removes the fallback at the end. It ignores an incomplete last line from a killed worker and skips a bad
  fallback line or event with a warning.
- Case or step recording failures outside a failing step log a warning and leave the case outcome intact.

### Finishing a run

Results that started but did not finish become `stopped`. Cases that never started stay `not run`.
If finalisation fails, the recorder tries to write an `error` state with a masked reason. If that write also
fails, the row can stay `running` until recovery. The terminal reports the recording failure.

| When it applies, in order | Run state | Reason if supplied |
|---|---|---|
| Stop requested by the run starter | `stopped` | |
| Ctrl+C during pytest | `interrupted` | |
| Usage error | `error` | Masked pytest output, or `Usage error (exit code 4)` |
| Collection failure | `error` | `Collection failed` |
| No cases collected | `error` | `No cases were collected` |
| Internal error or unexpected pytest exit | `error` | Masked pytest output, or `pytest exited with code <N>` |
| A case fails or errors | `failed` | |
| A case starts but does not finish | `failed` | `One or more cases stopped before finishing` |
| No cases ran | `error` | `No cases ran` |
| Every case that ran was skipped | `error` | `Every case was skipped` |
| At least one case passed and no rule above applies | `passed` | |

Pytest exit codes 0 and 1 use the case counts. Code 2 can mean an interruption, collection failure or early stop.
The starter uses the case counts for code 2 when pytest leaves no final state or output, as can happen when xdist
stops at `-x` or `--maxfail`. A `pytest.exit()` message can supply an error reason. Codes 3, 4 and 5 mean internal
error, usage error and no cases collected.

## Run lock

`sta_fw.runlock` allows one recorded run per work folder. A plain run takes no lock. The lock does not coordinate
separate work folders or machines that use the same environment.

- The pytest controller holds an operating-system lock on `<work_folder>/run.lock` until it ends. Other processes
  can read the run ID from the file. The starter holds a second lock in the run's own files folder until it
  finalises the run.
- A second recorded run is refused with `A run is already in progress in this work folder: <run id>`.
- The operating system frees a lock when its holder dies. Pytest releases locks during cleanup even if another
  plugin's unconfigure fails. A forked child closes its copy of the lock file descriptor. The parent keeps the lock.
- Recovery checks for "running" rows whose run lock is free. A managed start recovers them after selection and
  preflight pass. The dashboard also checks at startup. The run becomes "interrupted", started results become
  "stopped" and the rest stay "not run". If a run cannot be closed, the framework logs a warning with its masked ID.

## Starting runs

`sta_fw.runner.start_run` starts pytest inside the same project boundary as the collector.

- The starter takes the work-folder lock and writes the run ID before collecting the catalogue. It matches the
  selected `(case_id, variant)` pairs against the catalogue. Zero or multiple matches for any pair, or a variant
  ID containing a secret, block the run before it writes a selection file or run record.
- When the work folder already has a database, the starter closes abandoned runs before the checks, so a refused
  start still closes them. Otherwise it prepares the database after the checks. For a run that passes the checks,
  it takes the run's own lock, writes the selection file and creates the run and its "not run" results before starting pytest.
- It uses xdist even at limit 1 so a case stuck in native code costs one worker and the run can continue.

```sh
pytest --env ENV --run-id RUN_ID --selection=FILE --browser BROWSER [--headed] -n LIMIT --dist loadgroup
```

`--headed` is passed when the run [shows the browser](#visible-browser).

The work folder stays reserved from before collection through the run lock handoff to the pytest child.

- The child gets `PYTHONUTF8=1` and `PYTHONDONTWRITEBYTECODE=1`. See [Child processes](security.md#child-processes)
  for its inherited environment. Folder resolution and checks use the caller's environment.
- Secret values shorter than 4 characters block the run and the error names the variable. Masking such short
  values would mangle ordinary text. A refused start masks any environment, browser and pair names it echoes.
- The starter keeps the last 64 KB of output. It masks known values and cuts secret fragments where the window
  starts or where a secret is still being written. It reads Windows pipe `\r\n` as `\n`. At finalisation it
  reads secrets again and masks output with both sets.
- A watcher finalises the run when pytest ends. It leaves a recorded final state intact. If pytest did not
  record the end, the watcher applies the [run outcome rules](#finishing-a-run). When pytest exits on its own,
  the starter tries to end the remaining processes in its group.
- `stop()` requests termination of the [process tree](#process-trees). The watcher retries termination and
  records `stopped` when it writes the final state for that stop. If the starter cannot write the final state,
  it produces a note that the CLI prints and the Run page shows.

## Backup and restore

### Backup

`sta_fw.backup` writes a backup after a recorded run and when the dashboard closes. After a run, pytest's plugin or
the starter that finalises the run writes it.

- SQLite's `Connection.backup()` makes a consistent single-file snapshot in the work folder in non-WAL mode.
  The framework checks it with `integrity_check`, copies it under a temporary name, then swaps it into
  `<output_folder>/<project>/backups/<user>_<machine>.sqlite`. It never opens a backup as a database in that folder.
  The temporary copy preserves the existing backup if copying stops before the swap.
- `<work>/backup.lock` allows one backup or restore at a time per work folder. A snapshot gives up after 60 s
  if the database stays locked. A restore waits up to 5 minutes for another restore and uses the database that
  restore installed. POSIX flushes the backups folder after the swap. Temporary files older than 24 h are reclaimed.
- A snapshot needs a known `user_version` and a `runs` table to replace a backup.
- The framework refuses a backup if the backups folder or database is a link, or the work folder has a problem
  that blocks runs. It also refuses to overwrite a backup from a newer framework or a backup whose header names
  a different project ID. A backup without a project ID can be replaced.
- A failure or skip leaves the run outcome intact. The backup writer stores a masked note in `runs.backup_note`
  when possible. The pytest plugin prints `sta-fw: Backup failed: <reason>` or `sta-fw: Backup skipped: <reason>`.
  If the run starter writes the backup, the CLI or Run page shows the starter's note without the `sta-fw:` prefix.

### Restore

`sta_fw.backup.ensure_project_database()` is the shared entry point that restores history before creating a
database. A recorded run, the run starter (including `sta-fw run`), Cases refresh and published run import use it.
The dashboard also checks for a backup at startup.

- When the work folder has no database, restore tries all backups for the current user before other users'
  backups. It tries each group newest first. It skips damaged backups, backups from a newer framework and backups
  from another project. It checks the header ID first and uses the recorded project name to decide. It upgrades
  an older database and claims one without an owner.
- Candidates must be regular files with one name. Restore opens them without following links or reparse points or
  blocking on a named pipe (FIFO). It refuses second hard links. A refused candidate is listed with its reason, like
  a damaged one; when every candidate was refused, the restore fails and no empty database is created.
- The restored file does not replace a database created during the restore; that database is used instead, so two
  restores at once (for example a Cases refresh and a run) both succeed. The restore installs the file under its
  final name and removes the temporary name at once; a temporary name left by a killed restore (the same file as the
  database) is removed at the next open. On Linux and macOS, a work folder on a file system without hard links
  (such as exFAT) cannot take a restored file without the risk of replacing such a database, so the restore fails
  there with a message. Leftover `-wal`, `-shm` or
  `-journal` files block the restore. A local storage error aborts the restore instead of trying an older backup.
- If the dashboard's startup restore fails, it skips startup recovery of abandoned runs, publishing and import.
  It also skips its close-time backup to keep a partial history from replacing a good backup.
- If a database creation call cannot restore the backup, it reports `Database restore failed: <reason>` and creates
  no database. The next call retries the restore. A Cases refresh can create the database if the retry succeeds.
- A successful backup can restore results whose published folders were removed. At startup, the dashboard scans
  all available published runs, regardless of the backup's date.

## Publishing

`sta_fw.publish` and `sta_fw.published_run` stage the run in its work folder when a recorded run ends. The pytest
plugin or the starter that finalises the run publishes it before backup. The staging folder is `publish/` inside
the run's work folder.

| Staged item | Contents |
|---|---|
| `run.json` | Schema version, run, results with steps, tags, references, apps and titles, and the manifest |
| `report.html` | The run report |
| `artifacts/` | Valid step screenshots named `screenshot-N.png`. Generated names keep source paths out of reports |
| `allure/index.html` | The [Allure report](#allure-report), if generated |

- The manifest gives the size and SHA-256 of `report.html`, the Allure report if present, and accepted
  screenshots. See [Traces and screenshots](security.md#traces-and-screenshots) for trace handling.
- Matching absolute paths that remain in masked reasons or error text, including paths outside the project,
  become `[path removed]`. A variant ID containing a matching path becomes a `path-variant-<n>` ID unique
  for the case.
- The framework copies the staging folder once to `<output_folder>/<project>/runs/<YYYY-MM>/<run-id>/`.
  Folder permissions follow the process file-permission mask (`umask`). The framework writes `COMPLETE` last.
  Nothing in the published copy changes afterward.
- If the output folder is unavailable, the run stays "not published" and keeps the stage for retry. At startup, the dashboard retries
  this machine's pending runs. Publication has its own state and reason and leaves the test outcome intact.
- An existing folder with the same run ID and different content is a conflict and is never overwritten. A folder
  with the same `run.json` counts as published only if every manifest file verifies and `COMPLETE` is present.

## Importing

At startup, the dashboard imports valid run folders from `<output_folder>/<project>/runs/`. It reads only folders
inside this path. Discovery skips entries whose names fail the month or run ID format checks.

- `run.json` must be at most 50 MB, satisfy its schema, name the project, and match the folder's run ID and month.
- Manifest paths must be relative and stay inside the run folder. Each listed file must be present and match its
  size and hash. Import also checks for `COMPLETE`. Under `artifacts/`, screenshot basenames must end in `.png`,
  fit within 80 characters and use only ASCII letters, digits, dots, underscores and hyphens. A name cannot
  start with a dot.
- Text must fit the storage limits. Run counts must match the results.

| `run.json` schema | Allure requirement |
|---|---|
| 1 | Neither a report nor a reason is present. The publisher uses schema 1 when `allure_report` is off |
| 2 | The manifest lists the report or `run.json` gives a non-blank reason for its absence. It cannot have both |

| Import issue | Cause |
|---|---|
| `syncing` | `COMPLETE` or a required file is missing, a file cannot be read, or a listed file has a different size or hash |
| `damaged` | A path, schema, project, ID, month or text is invalid. A run whose `run.json` names another project keeps this state, with the reason `Run belongs to another project` (`publish.OTHER_PROJECT_REASON`) kept apart from `Run id does not match its folder` |
| `conflict` | The run ID already exists with different content |

Import issues are listed in `published_run_issues`. Import uses the run ID and repeating it changes nothing.
If a published folder disappears, the run becomes "files removed" and retains its results.

## report.html

Every successfully staged recorded run gets a `report.html` built with an autoescaped Jinja2 template. It opens
offline without scripts or outside resources and meets WCAG 2.2 AA. It shows a summary, then Area > Workflow >
Scenario > Case, with steps, timings, failure messages and links to the staged screenshots. Times use an explicit
UTC format.

## Allure report

`sta_fw.allure_export` builds an Allure report unless `allure_report: false`. With the setting off, the framework
writes no Allure files.

- Staging uses `allure-python-commons` to write Allure results from stored run data. Area, workflow and scenario
  become suite levels. Tags and references become labels. Steps include status, timing and masked errors.
  Screenshots are attachments.
  Allure uses the same screened screenshots and path-masked text as `run.json`.
- `sta_fw.tools` looks for Bun on `PATH`, then in the install folder's `bin/` directory. The install folder
  is `$BUN_INSTALL` or `~/.bun`. It looks for Allure 3's script at
  `install/global/node_modules/allure/cli.js` under that folder.
  The framework runs `bun --bun <cli.js> generate` as an owned process tree with a time limit.
- The command passes the relative `results` folder because Allure reads it as a path pattern (glob). It uses a
  masked title and puts its home, temp and cache folders inside the scratch folder.
- The framework removes the Google Tag Manager loader and adds a Content Security Policy that blocks network
  requests from the report's code. It stages the single file as `allure/index.html` and lists it in the manifest.
- A missing tool, a failed or timed-out build, a missing `index.html` or an outside script, stylesheet or image
  causes publication without Allure. `runs.allure_report_reason` and `run.json` carry the reason.

## Clean up

`sta_fw.cleanup.plan_cleanup(project, folders, before=cutoff, scope="local")` previews deletion. It shows the
count and size of eligible run folders older than the cutoff and gives reasons for inspected candidates it
skips. It can pass over invalid month or run names, unreadable month directories and entries outside the cutoff
without a skip record. The cutoff is a timezone-aware instant or the start of a UTC date. The comparison uses
the UTC start in each run ID.

| Scope | Eligible files |
|---|---|
| `local` | This machine's traces, screenshots and staged files in `<work_folder>/runs/<YYYY-MM>/<run-id>/`. |
| `published` | Runs in `<output_folder>/<project>/runs/` with a verified `run.json`. |

Both scopes require a run in local history. Published cleanup also checks that `run.json` matches the project,
run ID and month.
Local deletion blocks new recorded runs while it holds the work-folder run lock. Local preview takes the lock
if it has claims to recover.

Cleanup leaves these alone:

- Active or unpublished runs and runs from another project.
- The database, its companion files such as `-wal`, and the backups folder.
- Anything outside the two `runs/` folders, invalid month or run ID folders, links and Windows reparse points.
- Folders on another device or bind mount.

`apply_cleanup(plan)` deletes planned runs that remain eligible.

- Cleanup checks each folder's contents and metadata again just before deletion.
- It renames the run folder into a temporary claim folder in the same `runs/` root. The short name keeps paths
  within the Windows limit. Cleanup checks that the moved folder is the same directory.
- For local cleanup, a rename commits the deletion and leaves the publication state alone.
- For published cleanup, an update marks the run "files removed" and keeps its results and rows. Cleanup deletes
  the claimed run after the update. If the write fails, cleanup renames the run folder back. Published cleanup
  also removes eligible month folders when they are empty. Removing a published month leaves the catalogue and
  Insights counts intact.

Both preview and apply recover claims for the applicable owner and scope. They can finish a previously committed
deletion or restore a run folder from an interrupted cleanup.

## Dashboard

`python -m sta_fw.dashboard --project PATH [--port N] [--no-browser]` starts the NiceGUI dashboard on
`127.0.0.1` only.

- The dashboard opens on Setup.
- At startup, the dashboard checks for a [backup to restore](#restore). If the check succeeds, it closes abandoned
  "running" runs, publishes pending runs and imports published runs. It logs restore, publish or import failures
  with their reasons.
- On close, the dashboard stops the runs it started and leaves other runs alone. It refuses new starts, waits for
  any start still collecting cases and stops that run too. It logs how many runs it is stopping first. The runs share a 180 s deadline to finalise as "stopped", publish and back up. The dashboard logs
  any run still active at the deadline and leaves it for startup to close as "interrupted". It then
  [backs up the history](#backup-and-restore), also when stopping a run failed.
- Ctrl+C, SIGTERM or SIGHUP from a closed terminal triggers shutdown on Linux and macOS. Ctrl+Break triggers it on
  Windows. SIGHUP is handled only when it has its default action, so a dashboard started under `nohup` keeps
  running after a logout. After shutdown on Ctrl+C the dashboard exits with code 130, without a traceback.
- Every page shows a "Waiting for you" notice while a case of a recorded running run (any dashboard or
  `sta-fw run` run, or pytest with `--record`)
  [waits for a person](#sign-ins-that-need-a-person). It names the case, app and blocker, shows the screenshot and
  offers "Continue" and "Fail this case". The browser tab title starts with "Waiting for you - " meanwhile.
- A page that cannot use the work folder shows `The work folder cannot be used: <reasons>`. If it cannot read
  the history, it shows "Could not read the run history on this computer. Check Setup and try again."
  A database file with a second name or a link counts as a work folder problem, so History and Insights never
  read it.

### Switch project

"Switch project" opens another client project on the same computer. The running dashboard never loads another
project's cases, because each project pins its own framework version in its `uv.lock`. It hands the folder to
the [launcher](#launchers) that started it and closes; the launcher then starts the chosen project's launcher.

- Without `STA_FW_SWITCH_FILE` (a dashboard started by hand), the page explains that switching needs the
  launcher and offers no folder controls.
- The folder list opens on the folder that holds the current project. A "Folder path" field takes any path,
  with `~` for the home folder, and "Up one folder" moves up. The list shows test projects first, then other
  folders, each in name order. It hides dot folders, names that are not valid UTF-8 and, on Windows, hidden and
  system folders. It shows at most 500 folders and says so when it cuts the list.
- A test project is a folder with `automation.yaml`. Choosing one reads only its `automation.yaml`, with the safe
  YAML loader. Opening it needs this system's launcher (`start.cmd` or `start.sh`) and readable settings, and
  it must not be the open project. On Linux and macOS a path with a line break is refused. On Windows a network
  path that begins with `\\`, such as a network share, is refused, because `cmd.exe` cannot start the launcher
  there; the page asks for a drive-letter path.
- The confirmation shows the project name and path and says that opening a project runs its code on this
  computer. "Open project" is refused while a run this dashboard started is going or starting, while a Setup
  install is running, and once the dashboard is closing.
- "Open project" checks the folder again. In one step with no wait, it refuses new runs, writes the path to the
  switch file (UTF-8 with CRLF on Windows, the file-system bytes with LF elsewhere) and schedules the close on
  the event loop about a second later, so the close happens even if the page goes away. If the write fails,
  runs are allowed again and the page says to start the other project's launcher. Closing backs up the history
  as for any close.
- While a lookup runs, the page marks its buttons `aria-disabled` instead of disabling them, so keyboard focus
  stays. Opening a folder from the list moves focus to the Folders heading, because the list is rebuilt.

### Setup checks

Setup shows the output and work folders. "Open output folder" and "Open work folder" open only existing folders.
If the platform's file manager is unavailable, Setup shows "Could not open the folder. Try opening the path shown above."

"Passwords and keys" lists every secret the environments declare, with one row each:

| State | The row shows |
|---|---|
| Not set | An empty hidden input, "Not set", and Save |
| Saved in this project's `.env` | Eight dots, "Saved", and Change |
| After Change | An empty hidden input with Save and Cancel; Cancel keeps the saved value |
| Set by the computer's own settings | Eight dots and "Set by this computer's settings", no button |

The dots are always eight and are display text, not an input value; a saved value is never read back, sent to
the page or logged. Saving updates only its own row, and neither a save nor "Check again" clears a box someone is
typing in: the hidden inputs hold no value on the server, so a later page update cannot reset them. A value whose
saved form spans several lines is refused, naming the variable, because replacing it line by line would leave part
of the old value in `.env`. See [Secrets](#secrets).

Checks run off the event loop when the page opens and on "Check again". Failures show what to do; a
missing secret points to "Passwords and keys" on the same page, while `sta-fw check` says to set it in the
environment or `.env`. Bad or unreadable configuration appears as a failed "Project settings" check.

| Check | What it verifies |
|---|---|
| Python | Version 3.15 or later |
| Required packages | Packages are in sync according to `uv sync --locked --check` |
| Chromium | Launches headless |
| Visible browser | Shown only as a warning, on Linux without `DISPLAY` or `WAYLAND_DISPLAY`. See [Visible browser](#visible-browser) |
| Secrets | Shows which names are set or missing for each environment. Values are hidden |
| App addresses | Probes every environment's addresses and displays only scheme, host and port |
| Git | Installed |
| Output and work folders | [Placement](#folders), then output writability. Work must be on a local disk |
| Bun and Allure 3 | Installed. Warnings only, when `allure_report` is enabled |

If output placement is invalid, Setup creates no output folder or write probe. Each address probe uses its own
HTTP client to keep cookies from passing between apps or environments.

| Address response | Setup status |
|---|---|
| 2xx or 3xx | "reachable" |
| 401 or 403 | "needs sign-in" |
| Anything else | "not reachable" |

### Setup fixes

- Setup offers a Fix button for missing Bun or Allure only when Allure checks are enabled. uv and Git have no
  Fix button. Fix opens a panel with the exact command. Only "Install" executes it.

  | Tool or platform | When Fix is available |
  |---|---|
  | Bun on Windows | Windows 10 1809 (build 17763) or later |
  | Bun on Linux | `unzip` is available. Otherwise, Setup asks for it first |
  | Bun on macOS | Bun is missing |
  | Bun on other platforms | Setup links to Bun's installation instructions |
  | Allure | Bun is present. The command uses `bun install -g allure@3.34.1` |

- See [Setup tools](security.md#setup-tools) for the Bun install command and download rules.
- The install runs off the event loop as an owned process tree. It has a 10-minute limit independent of output
  delivery and streams up to 16,384 characters of masked, escaped output. Its environment allows home, `PATH`,
  proxy variables and `BUN_INSTALL`. Checks run again after the install.
- An OS file lock next to Bun's folder permits one install at a time across the dashboard and `sta-fw check --fix`.
  The check runs again immediately before installation and installs only if needed. Other tabs' stale panels close.
- `sta-fw check --fix` needs a terminal and asks "Run this? [y/N]" for each fix.

### Cases page (`/cases`)

- Opening the page or using "Refresh cases" collects the catalogue in a child process off the event loop. The
  dashboard process records it in SQLite after collection. Failure keeps the previous catalogue. A variant ID
  containing a known secret prevents recording and the message names only the case IDs.
- The tree has a checkbox at each level from area to workflow, scenario, case and variant. A partly ticked level
  is "mixed".
- Filter by tags, reference key and value, declared app or last result. A case must have every selected tag.
  "Select all shown" replaces the selection with only visible cases.
- "Run suite" opens the summary. "Start run" launches the suite. A suite entry with no match is shown and blocks
  that suite.
- The summary shows the environment, parallel limit, case count, serial keys and blocking problems. You can
  change the environment, parallel limit and "Show the browser while cases run" for this run. The summary says
  what a sign-in that needs a person does with that choice. The summary says traces stay on this machine and are
  never published. It warns that failure screenshots can be published if screenshots are enabled and at least
  one selected case lacks `no_screenshots`.
  See [Traces and screenshots](security.md#traces-and-screenshots) for retention.
- Blocking problems include missing secret names for the environment, an app used by a selected case with no
  address, and selected cases without `read_only` in a production environment. The starter applies the same
  `sta_fw.runner.blocking_problems` checks to a fresh catalogue before recording.
- Changes to selection, filters or the catalogue close the summary so it can start only the run it shows.
  If a run is in progress, the start refusal links to that run.

### Run page (`/run`, `/run/<run-id>`)

- `/run` shows an active run this dashboard started, or the newest run marked "running" on this machine in local
  history whose own run lock is still held (a run whose process died, such as after `kill -9` or a closed Windows
  console, is not shown). The run can come from `sta-fw run`, another dashboard or before a restart. If there is
  no such run, the page shows "No run is in progress. Go to Cases to start one." The route `/run/<run-id>`
  opens the named run.
- The page polls the database off the event loop about once a second. It shows the run's elapsed time and active
  serial keys and counts by status. Each case row shows the title and ID, variant, status and current step.
- For a run this dashboard did not start, each poll also checks that the run's lock is still held. When the
  process has ended without finishing the run, the page stops polling and says "This run's process has ended. It
  will be closed as interrupted the next time a run starts."
- The browser tab title is "Run - <project>" until the page has loaded the project's secret names, then
  "Run <run-id> - <project>" with the run id masked.
- Stop is available for an active run this dashboard started, including after a page reload. If Stop fails, the
  page announces the failure and keeps Stop available while the run continues. When processes of a stopped run
  survive the final clean-up, the end note says "Some processes of this run could not be stopped".
- When a run has finished, the page offers "See it in History" and, once the run's report has been written
  (after the cases finish, while the run is finalised), "Open run report". It opens the report the same way
  History does, through `history_store.prepare_report_to_open`. If it cannot, it says to select "See it in
  History" and open it there, since the page has no "Refresh history".
  When the dashboard starts an automatic retry of the run's failed cases, the page links to it.
- The final status line shows the starter's masked backup note or falls back to the note in history, which survives
  a dashboard restart. It also shows why the dashboard could not record a run's end if it started that run.
  The end note lasts for the dashboard process.

### History page (`/history`)

- The page lists finished local and imported runs newest first, 20 per page. Each row shows the time in the
  machine's time zone, state, environment, machine, source, counts by status, publish state and reason for any
  missing Allure report. Import problems ("syncing", "damaged" and "conflict") appear separately.
- Under the heading, "Results for <project name>" names the project whose history is shown. Runs are matched
  to a project by the `name` in `automation.yaml`; two copies of a project with the same name share one history
  and cannot be told apart.
- A shared run that belongs to another project is listed under the import problems as "This run belongs to
  another project, so it is not shown here. Open that project to see it." Other damaged runs keep their advice
  to ask the person who ran it to share it again.
- A run whose tests are no longer all in the project says, for example, "3 of the 4 tests in this run are no
  longer in this project. You can look at the results, but those tests cannot be run again from here." The
  comparison uses the test list the Cases page last saved and the same matching as "Run failed cases again"
  (`history_store.missing_tests` and `select_failed` share it, including imported path variants). The list is
  read once per page, off the event loop. When it cannot be read, or was never saved, no run shows the note.
- The source reads "Ran on this computer" when the run's machine is this computer, "Ran on <machine>" for a run
  restored from another computer's backup, and "Imported from <machine>" for an imported run.
- The platform's opener opens reports and traces as files with an allowlisted environment and no shell. The
  dashboard never serves these files. It refuses links and reparse points anywhere below the run folder.
- An Allure report is available only when the manifest lists it with matching size and hash. History shows
  "Report files removed" in place of report links when the published files are gone.
- "Run failed cases again" appears for runs with failed or errored results. It opens the same "Review run" panel
  as Cases and lists missing variants. "Start run" launches the failed or errored variants that still exist.
  A `path-variant-<n>` ID from a published run matches a current variant only when exactly one variant of that
  case would get that placeholder; otherwise it is listed as missing. The page keeps showing the placeholder.
  The checks run off the event loop, and the button waits for them.
- Each run offers "Open run folder": the shared folder of a published run, else the local folder of a run made on
  this computer. If the file manager cannot open it, History shows the folder's path.
- "Share this run" opens a small panel. The report is always included. "Screenshots" (ticked, shown only when
  the run shared some) and "Browser recordings" (not ticked, shown only for this computer's runs that saved
  traces) choose the rest, and the panel says the file may include sensitive data such as customer details.
  "Save zip file" zips the run's `run.json` and the files its manifest lists, each checked against the
  manifest's size and hash while it is written, into the user's Downloads folder, and "Cancel" closes the
  panel. A mismatch leaves no zip. Without screenshots the zip holds a `README.txt` saying the report's
  screenshot links will not open; the report itself is never edited, since its hash is checked. The Allure
  report (`allure/index.html`) is one file with the screenshots stored inside it, so it is left out with them,
  and `README.txt` says so. Ticked
  recordings go in `recordings/` (see [security](security.md#traces-and-screenshots)). The zip's name holds the
  project, local start time, outcome, cases and environment (masked, cut to 60 characters) and the run id's
  random ending.
- "Why cases failed" shows one card per failed or errored case: the case title, one plain sentence on why it
  failed, "Failed at:" with the title of the first step that failed or ended in an error, such as a timeout or
  a failed click (left out when no step did) and, for this computer's own runs, "See screenshot" and "Open
  browser recording". "Technical details" is closed at first and holds the case ID and the full stored error,
  with local paths hidden. A case that passed in the automatic retry says: "This test failed, then passed when it ran again. The problem may come and go. If it keeps
  happening, tell the person who maintains these tests."
- The sentence comes from `sta_fw.failure_reasons`, a table of rules where the first match wins. A rule uses only
  wording the error itself proves: a person's sign-in hand-over and how it ended, a failure while getting ready,
  a site that could not be reached (a refused, reset or timed-out connection, a name that does not resolve, no
  network, an unreachable address; a redirect loop or an aborted page did answer), the case's time limit, a
  page that did not load in time, the expected and the shown value of a check (an element's text, value or
  count, the page address, the page title, or a check with its own message; never a "not" check, and never a
  pattern or a list, which Playwright prints as code), an item that was not on the page, a button or field
  that was switched off, and a failure while cleaning up. Anything else gets "This test failed, and we could
  not tell why." The note that a step screenshot could not be taken is ignored. The run report shows the same sentence above "Failure details",
  which sits in a closed "Technical details" section; the report works it out when it is written, so `run.json`
  carries no extra field.
- Import problems carry a plain next step ahead of their stored reason.
- Clean up takes a scope and date in the machine's time zone. The cutoff is local midnight at the start of
  that date, expressed as a UTC instant. See [Clean up](#clean-up) for the API's cutoff options.
- Preview shows the [cleanup plan](#clean-up), including the count, size and reasons for skipped candidates.
  Delete requires confirmation with the count and the cutoff in `YYYY-MM-DD HH:MM:SS ZONE (UTC±hh:mm)` format.
  The confirmation says whether deletion affects only this machine or everyone who syncs the shared folder.

| File | Where History opens it |
|---|---|
| Published `report.html` and Allure report | A private copy verified after copying, with `report.html` screenshots |
| Report from an unpublished local run | The staged report in the work folder |
| Saved trace | The trace in the work folder, only for this machine's own runs |
| Failure screenshot | `artifacts/` of the run in the work folder, only for this machine's own runs |
| Run folder | The platform's file manager, at the published run folder or the local run folder |

### Insights page (`/insights`)

- Group local and imported runs together by area, workflow, app, tag or reference. Choose the last 7, 30 or 90 days
  (default 30), or a from/to date pair in the machine's time zone. The view can filter to one environment.
- Area and workflow groups show their titles, as on the Cases page (the folder name when there is no title).
  When two groups in one table have the same title, each adds its folder in brackets, for example
  "Accounts (accounts_old)".
- Each number opens the cases behind it. Each group uses these measures.

  | Measure | What it covers |
  |---|---|
  | Case count | Distinct cases in the selected date range and environment |
  | Latest result | The newest matching finished run for the group |
  | Pass rate | The last N matching finished runs for the group (default 10) |
- Variants count as one outcome per case per run. Skipped cases appear but do not count toward the pass rate.
  Stopped or interrupted runs keep their recorded outcomes.
- Automatic retry runs (label starting with `auto_retry.RETRY_LABEL_PREFIX`) are left out, so a retry that
  passes cannot hide the first failure.
- Tables and case lists show 50 rows per page. Totals cover the whole selection. Filters are locked while a
  parameterised, read-only query runs off the event loop. That query reads the figures and the cases behind
  them together from one snapshot. Area and workflow grouping also looks up current titles.
- "No runs match these filters" is distinct from having runs with no value for the selected grouping.

## Command line

`sta-fw` (`sta_fw.cli`) accepts `--project PATH` for each command. It defaults to the current folder.

| Command | Behavior |
|---|---|
| `new-project <folder>` | Copies the template and prints the destination. See [Project template](#project-template) |
| `dashboard` | Starts the dashboard. This is the only command that imports NiceGUI |
| `run` | Requires either `--suite NAME` or `--selection FILE`, plus `--env ENV`. Accepts `--parallel N` and `--show-browser` or `--hide-browser` |
| `catalogue` | Lists each app's reusable public actions and their docstrings from the code |
| `check` | Prints the Setup checks from `sta_fw.setup_checks`. A failure gives a non-zero exit. Warnings alone pass |

### Run output and exit codes

- `run` uses the same restore, recording and publishing as the dashboard. It runs without starting the dashboard.
  Chromium follows the project's `show_browser` unless `--show-browser` or `--hide-browser` says otherwise. The CLI
  prints one line per finished variant, a line when a case waits for a person, and a summary with the publish
  state.
  If publication fails, it gives the reason from `runs.publish_reason`.
  It also prints the starter's end note and backup note if present, using the history's backup note as a fallback.
- An unknown environment name is never echoed. If the output stream closes during a run, the CLI requests a stop
  and waits for finalisation before exiting.

| `run` exit code | Meaning |
|---|---|
| 0 | The run is `passed`. It can include skipped cases if at least one case passes |
| 1 | The run starts but fails, errors or is interrupted, or the output stream breaks |
| 2 | The run cannot start |
| 130 | The run ends in `stopped` state, or an interrupt reaches the CLI before a run starts |

Code 2 covers usage errors, unknown suites or environments, pre-run blocking checks, production refusal, an active
run and failed restore.

| Platform | Closing the terminal or stopping the process |
|---|---|
| Linux and macOS | SIGTERM and SIGHUP (closed terminal) work like Ctrl+C; SIGHUP only when it has its default action, so `nohup sta-fw run` keeps running after a logout |
| Windows | Closing the console ends the job. At the next start, the run is closed as "interrupted" |

If a run has started, the starter handles a stop by finalising the run, publishing it and backing up the
database. Further stop signals wait while it finishes. An interrupt before the run starts can return 130
without a run to publish.

## Project template

`new-project` copies `sta_fw/template`. The sample app, area, workflow and scenario include two cases that pass
offline and a suite.

| Included file | Purpose |
|---|---|
| `automation.yaml`, `environments/` | Project display name and configuration |
| `.env.example` | Variable names only |
| `.gitignore` | Ignores `.env` and run output |
| Pytest settings | Turn off the cache provider with `-p no:cacheprovider` so direct runs keep cache files out of the repo |
| `.python-version` | Python 3.15 |
| `pyproject.toml` | Pins the framework by Git URL and `v<version>` tag |
| `docs/guide.md` | Setup, sample and conventions for people and coding assistants, including `app.expect(locator)` |
| `docs/running.md` | Running tests and reading results from the dashboard, for people who do not write cases |
| `AGENTS.md`, `.agents/` | Agent entry point, startup, conventions and handoff |
| `start.cmd`, `start.sh` | Launchers |

- The distribution name uses the lowercase folder name with each group of characters other than ASCII letters
  or digits replaced by a hyphen. It trims leading and trailing hyphens and appends `-cases` to avoid dependency
  name collisions. For example, `Order Entry` gives `order-entry-cases`. If the normalized name is empty, it
  uses `automation-cases`.
- The destination must be absent or empty. `new-project` creates it if needed. It refuses links, junctions and
  paths with a linked component. If the copy fails, it removes the files it copied and the folders it created.
- The CLI prints the supplied destination as a parsed path. For a relative folder it includes the `--project`
  path when explicitly supplied.
- `new-project` copies the template without a lockfile. Resolving the release and its dependencies requires
  access to the sources. See [Launchers](#launchers) for first-run locking.

## Launchers

- `start.cmd` and `start.sh` find `uv` and Git on PATH, outside the project. `start.cmd` uses
  `setlocal EnableExtensions DisableDelayedExpansion` to preserve `!` in paths.
- When uv is not on PATH, the launcher first looks in uv's install folders (below), so a uv installed earlier is
  used even when the session's PATH does not include it yet. Only if uv is not there either, it offers to run
  the official Astral installer. Only `y` or `Y` starts the install.
  Linux and macOS require terminal input and curl for the offer. If the install is declined, unavailable or
  unsuccessful, the launcher prints the manual command and exits with code 1.
- uv's install folders, checked before an offer and again after the install, are `UV_INSTALL_DIR`,
  `XDG_BIN_HOME`, `XDG_DATA_HOME/../bin` and `~/.local/bin`, in that order. On Windows, the last location is
  `%USERPROFILE%\.local\bin`. The launcher uses an absolute path outside the project and skips filesystem
  roots, so it can continue without a new terminal or executing a project copy.
- On Windows, when Git is not on PATH, the launcher looks in `%ProgramFiles%\Git\cmd` and
  `%LOCALAPPDATA%\Programs\Git\cmd`, in that order. If Git is not there and `winget.exe` is on the launcher's
  allowed PATH, it offers to run `winget install --id Git.Git -e --source winget`, then looks in the same
  folders again whatever WinGet's exit code, because WinGet also fails when Git is already installed. It adds
  the found Git directory to PATH. When it cannot install or find Git, it prints the manual command and exits
  with code 1.
  Linux and macOS print the Git instructions and exit with code 1 because Git setup uses system tools.
- The launcher runs `uv lock` when `uv.lock` is missing, then runs `uv sync --locked`. A failed lock or stale
  lockfile stops the launcher with uv's message.
- It checks headless Chromium. On probe code 3, it runs `uv run --locked playwright install chromium`. Other
  nonzero probe codes stop the launcher with that code.
- It starts the dashboard with `STA_FW_SWITCH_FILE` naming a switch file in the user's temporary folder. On
  Linux and macOS, `mktemp` creates it empty under `TMPDIR` or `/tmp`; if that fails, the launcher says so and
  starts the dashboard without switching. On Windows it is a new name under `%TEMP%`, which the dashboard
  creates only when switching. After the dashboard exits, the launcher reads one line from it and deletes it. When the line names a folder with this system's launcher, it starts that
  launcher in the same window, so the chosen project syncs its own `uv.lock` and opens its own dashboard.
  Otherwise it exits with the dashboard's exit code. `start.cmd` reads the line under code page 65001 and
  restores the previous code page, so any folder name passes intact. It starts the next launcher without
  `endlocal`, because a window with delayed expansion would strip `!` and `^` from the path.
- `start.sh` waits for the dashboard in the foreground, so Ctrl+C and a closed terminal reach the dashboard as
  before. It removes the switch file on exit and after SIGINT, SIGHUP or SIGTERM, each of which takes effect
  when the dashboard has closed (exit codes 130, 129 and 143). A SIGTERM sent to the launcher alone therefore
  waits for the dashboard: forwarding it would need the dashboard in the background, where `sh` makes it
  ignore Ctrl+C.

## Example project

`example/` uses the `new-project` layout and an editable path source from this checkout because it checks the
framework end to end against the current code.

| App | Public practice site |
|---|---|
| `the_internet` | UI at https://the-internet.herokuapp.com. Page objects use role and label locators |
| `jsonplaceholder` | REST API at https://jsonplaceholder.typicode.com |

- The example has one `public` environment, six cases (seven variants) and a `smoke` suite. The cases include
  cross-app flows, a parametrized case, an `eventually()` wait and a `read_only` case.
- Cases that type or show credentials have the `no_screenshots` tag. Warnings are errors and Allure is enabled.
- The example runs with `-p no:cacheprovider`. The plugin turns off bytecode writes in every pytest run that
  loads it, so a direct example run writes nothing to the repo.
- Root gates type-check and lint the example without collecting it. The `network` test
  (`STA_FW_NETWORK_TESTS=1`) runs its smoke suite through `sta-fw run` and checks the published run.

## Secrets

`sta_fw.secrets.secret(name)` reads an environment variable into a `Secret`. During a run it refuses names absent
from the selected environment's `secrets:` so it can mask every value a case reads. `UndeclaredSecretError`
names the variable and environment file. See [Security](security.md).

`write_dotenv_values` (used by Setup's "Passwords and keys") sets variables in the project's
`.env`: a name already present is replaced where it stands and its repeats dropped, a new name is added at the
end, and other lines stay as written. Values are single-quoted so python-dotenv reads them back exactly; a
multi-line value, a name whose saved value spans several lines, an invalid name or a `.env` that is a link is
refused. The file is replaced in one step.

## Accessibility

`sta_fw.a11y.assert_accessible(page)` runs axe-core with the WCAG 2.2 A and AA rule tags. A failure names the page
without the URL's query or fragment because those can contain tokens. See [Accessibility](accessibility.md).

## Page objects

`sta_fw.base_page.BasePage` accepts a Playwright `Page` or an `App`. It holds the page and a `path`.
Subclasses supply the locator properties. `open()` navigates to the path using the page context's base URL
for relative paths. For an `App`, that base URL is its `ui_url`.

## Tests

| Location | Coverage |
|---|---|
| `tests/unit/` | No browser or network except tests marked `browser` |
| `tests/integration/` | Tests marked `integration` build the wheel, check plugin loading and run pytest on samples |

Tests marked `windows` exercise Windows-only APIs and skip on other platforms.

## Why it is this way

| Choice | Reason |
|---|---|
| Playwright | Auto-waiting reduces flaky tests. One API drives Chromium, Firefox and WebKit |
| pytest | Fixtures, parametrization for data-driven cases, markers and plugins for reports and parallel runs |
| httpx | A small, typed client for API calls |
| pydantic | Config and API contract validation gives clear errors for bad configuration or changed API responses |
| Package with a template | Each client pins a release and upgrades with a version bump. Shared framework code stays in the package |
| Framework-owned Playwright startup | API-only cases need no browser. Selecting a browser does not add a variant to every case |
| Per-app `expect` | Playwright's global assertion timeout is independent of the context timeout. Each app can use its own limit for both |
| File of case and variant IDs | IDs survive file moves and browser changes. A file avoids command-line length limits |
| Deterministic case order | xdist workers agree on collection order. Serial order holds at every parallel limit |
| SQLite WAL and `BEGIN IMMEDIATE` | Readers can work alongside a writer. A write transaction takes the lock up front, avoiding read-to-write upgrade failures |
| References indexed by `(key, value)` | `case_refs` and `result_refs` support indexed joins by reference. Adding a key needs no schema migration |
| Opt-in pytest recording | Debugging runs stay out of shared history |
| Immutable published files | Closed files avoid competing writes on a share. The marker and manifest handle out-of-order sync |
| Visible browser by default | A person sees the run and can finish a sign-in step that code must not do. Hidden runs fail fast instead of waiting for nobody |
| Waiting files in the run's folder | The dashboard and the case are separate processes with no other channel. Files need no new service, stay local and vanish with the wait |
| Saved sign-ins opt-in per app | A case that tests the sign-in page itself must start signed out |
| Automatic retry as a separate run | A retry inside the same pytest session would overwrite the first attempt's steps, screenshots and traces. A run of its own keeps both attempts and reuses "Run failed cases again" |
| Readable names on shared zips, not on run folders | The run id keys the database, run.json and every synced copy; renaming folders would break import |
| Passwords saved to `.env` | `.env` is per computer and ignored by git, so a tester's values never reach the shared project files |
| Optional Allure export | Gives teams a second report. `allure-pytest` would record cases twice and can attach unmasked output and logs |

Playwright also records debugging traces and includes an API request client. Selenium is an option only for a site
that needs a real-device grid.
