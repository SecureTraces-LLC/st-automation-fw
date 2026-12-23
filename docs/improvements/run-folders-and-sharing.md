# Dashboard improvements for non-QA testers

Improvements from the manual walkthrough of the dashboard (Aryan and Abhishek, 2026-12-21). The aim is the
non-QA tester: someone who runs the cases QA wrote and needs to find the results, understand why a case failed
and send it to the right person, without reading code or hunting through folders.

Branch: `aryan/run-folders-and-sharing` (local, not yet committed or pushed).
The framework's own docs are updated to match: `docs/requirements/framework.md` (Dashboard, Setup, Run, History,
Secrets and "Why it is this way") and `docs/requirements/security.md` (Secrets).

## What changed

| # | Change | Where |
|---|---|---|
| 1 | **Open run folder** on every past run | History |
| 2 | **Copy folder path** on every past run | History |
| 3 | **Share this run**: one zip with the report, run.json and failure screenshots, saved to Downloads with a readable name | History |
| 4 | **Why cases failed**: each failed case with a plain-language reason, the original error line, and its own screenshot and recording buttons | History |
| 5 | **Open run folder** and **See it in History** when a run finishes | Run |
| 6 | **Copy path** and **Create folder** for the output and work folders | Setup |
| 7 | **Auto-retry of failed cases**, and "Likely flaky" on cases that pass the second time | Review run, Run, History |
| 8 | **Passwords and keys** entered in the dashboard | Setup |
| 9 | **Choose folder…** to pick the output folder | Setup |
| 10 | **Safe upgrades**: update banner, no new runs on mixed code, one dashboard per project | Every page, launcher |
| 11 | **Plain-language problems** for shared runs that cannot be opened | History |

### 1. Open run folder (History)

- **Reason:** the only folder buttons were on Setup, and they open the top of the output or work folder. To
  find one run, a tester had to go through `runs/<month>/` and pick a folder named like
  `20261221T082443Z_Aryan_tklh0j`.
- **What it does:** opens that run's own folder. A shared run opens its shared copy in the output folder.
  A run not shared yet opens its local folder, if it ran on this computer.
- **Impact:** a run's files are one click away. The same safety checks as the report buttons apply: no
  links or reparse points, and no folder outside the project's run folders.

### 2. Copy folder path (History) and Copy path (Setup)

- **Reason:** when opening a folder fails (no file manager, remote desktop, a locked-down machine), the only
  advice was to "try opening the path shown above". That meant selecting text by hand. Testers also often
  need to paste a path into a chat or a ticket.
- **What it does:** copies the full path to the clipboard and confirms it in the status line.
- **Impact:** the "Could not open the folder" message now says what to do instead: copy the path and paste
  it into File Explorer.

### 3. Share this run (History)

- **Reason:** sending a result to a developer or a QA engineer meant finding the right folder and zipping it
  by hand. A tester could easily pick the wrong run, or include the traces, which can hold passwords.
- **What it does:**
  - Builds one zip from the files the run already shares: `report.html`, `run.json`, the failure
    screenshots, and the Allure report if there is one.
  - Checks each file against the run's manifest (size and SHA-256) while zipping. If anything differs, it
    shares nothing and leaves no half-written zip.
  - Never includes browser recordings (traces). They can contain typed text, cookies and tokens, so they
    stay on the computer that ran the cases. This matches the existing rule in
    [security.md](../requirements/security.md#traces-and-screenshots).
  - Saves the zip to the user's Downloads folder (the Windows known folder, else `~/Downloads`) and opens
    that folder.
- **Readable name:** for example `Public-practice-sites-2026-12-21-1301-failed-Suite-Smoke-pub_iux5fk.zip`.
  It holds the project, the local start time, the outcome, the cases and the environment. The run id's
  random ending keeps two runs from the same minute apart. Secrets are masked before the name is built,
  and the name is cut at 60 characters, so the outcome comes before the long parts.
- **Impact:** one click gives a file that can be attached to an email or a Teams chat and opened anywhere.

### 4. Why cases failed (History)

- **Reason:** a failed run showed only counts. The reason was buried in the report as a Python traceback,
  which a non-QA tester cannot act on.
- **What it does:** each failed or errored case gets a short label and one plain sentence, followed by the
  original last error line for the person who fixes it.

  | Label | When |
  |---|---|
  | Could not get ready | Failed in setup (sign-in, test data) |
  | Could not reach the site | Network or DNS errors (`net::ERR_…`, connection refused) |
  | Took too long | The case hit its time limit |
  | Page too slow | A page did not load in time (it names the wait, for example "within 10 seconds") |
  | Not found on screen | An element did not appear (the screen may have changed) |
  | Check failed | An assertion did not match |
  | Clean-up failed | The steps passed but teardown failed |
  | Unexpected error / Failed | Anything else |

- **Evidence:** each case has its own **Open screenshot** and **Open recording** buttons, opened from the
  failed case itself, so the tester no longer guesses which file belongs to which case. For runs imported
  from another computer, the page says that screenshots and recordings stay on the computer that ran them.
- **Impact:** a tester can tell a slow site or a setup problem (try again, or fix Setup) from a real bug
  (share the run). This is also the base for the AI step below.
- **Limits:** the rules match well-known Playwright and framework wording. An unknown failure falls back to
  a general sentence, and the original error line is always shown.

### 5. Run page when a run ends

- **Reason:** at the end of a run there was no next step on the page.
- **What it does:** once the run finishes, **Open run folder** and **See it in History** appear.
- **Impact:** the tester goes straight from "run finished" to the results.

### 6. Create folder (Setup)

- **Reason:** opening a folder that does not exist yet said "This folder will be created on the first run",
  and the tester could do nothing about it.
- **What it does:** the message now offers **Create folder**. It creates the folder (and its parents) and
  opens it.
- **Impact:** new machines can be checked before the first run. Errors say what to check (drive connected,
  write access).

### 7. Auto-retry of failed cases

- **Reason:** public and test sites are sometimes slow, so a case can fail once and pass the next time. Without
  a retry, a non-QA tester cannot tell a flaky case from a real bug, and either reports noise or ignores real
  failures.
- **What it does:**
  - A new checkbox in Review run, "If cases fail, run them once more to spot flaky ones". It is ticked by
    default and follows the new project setting `retry_failed_cases` (default `true`).
  - When a run ends as failed, the dashboard starts one more run of only the failed cases, labelled "Automatic
    retry of failed cases from run …". It uses the same environment, browser mode, limit and visibility.
  - The Run page links to the retry ("Follow the automatic retry of the failed cases").
  - In History, a case that passed in the retry is marked "Likely flaky: it passed when it ran again
    automatically".
- **Never retried:**
  - a stopped or interrupted run (a person or the computer ended it);
  - a retry run itself;
  - a run in "My browser" mode (it needs you there);
  - a case that failed because it "needed a person" (it would fail the same way again).
- **Why a separate run:** retrying inside the same pytest session would overwrite the first attempt's steps,
  screenshots and traces, because the history keys them per case. A run of its own keeps both attempts. It also
  reuses "Run failed cases again", so it needs no new dependency.
- **Impact:** flaky cases become visible, and testers get a clear signal of what to report.

### 8. Passwords and keys (Setup)

- **Reason:** to set a password, a tester had to find the hidden `.env` file, open it in an editor and type the
  exact variable name. Setup only said "missing: THE_INTERNET_PASSWORD".
- **What it does:**
  - Lists every password or key the environments declare, with where its value comes from: "Not set", "Saved on
    this computer", or "Set by this computer's settings".
  - A hidden password field and Save (or Replace) for each one. The value goes straight into the project's `.env`
    on this computer, then Setup checks again.
- **Safety:**
  - The value is never shown, sent back to the page or logged, and the field is cleared after saving.
  - Browsers are asked not to save it.
  - `.env` is ignored by git, so nothing reaches the shared project.
  - The file is rewritten in one step, keeping every other line. Values are quoted so they read back exactly
    (tested with quotes, backslashes, `#` and `${...}`). Multi-line values and invalid names are refused, and the
    error never shows the value.
  - A value set by the computer's own settings is listed but not editable, because it would win anyway.

### 9. Choose folder… (Setup, output folder)

- **Reason:** the output folder could only be changed by editing `automation.yaml` or an environment variable.
- **What it does:**
  - Browses this computer's folders inside the page, the same way Switch project does. ("Show folders", "Up one
    folder", click to go in, "Use this folder".)
  - Saves the choice as `STA_FW_OUTPUT_FOLDER` in this computer's `.env`, then checks Setup again.
  - Network paths are refused, as on Switch project, and a computer-wide setting that would win is named.
- **Why not a native "Browse" dialog:** the dashboard runs in a browser, and a browser cannot hand a local folder
  path to the page. The in-page browser does the same job with no new dependency.
- **Why only the output folder:** the work folder holds the history database. Moving it while the dashboard is
  open would start an empty history there, and the old history would never be restored. Testers rarely need to
  move it.

### 10. Safe upgrades

- **Reason:** the framework is installed from source (editable). Pulling an update changes its files under a
  dashboard that is already open. The modules it has already loaded stay old, while anything it loads later, and
  every run it starts, is new. This is a likely cause of the dashboard getting stuck after the update in our
  walkthrough.
- **What it does:**
  - At start, the dashboard notes the framework's files and the project's `uv.lock`. If they change while it is
    open, every page shows: "The test framework was updated while the dashboard was open. Let any run finish,
    then close this dashboard and start it again (start.cmd) to use the update."
  - Start run then refuses new runs, and no automatic retry starts, so no run mixes old and new code.
  - Starting the dashboard a second time for the same project checks for one already open (it must answer with
    a secret token from a per-user file):
    - if it runs the same code, the start opens it in the browser instead of starting a second one;
    - if it runs older code, the start says to close it first, and exits.
- **Impact:** an update can no longer leave a half-updated dashboard running, and double-clicking start.cmd
  twice no longer starts two dashboards on the same history.

### 11. Plain-language problems for shared runs (History)

- **Reason:** "Problems opening shared runs" showed reasons like "Waiting for files to match the manifest".
- **What it does:** each problem now starts with what to do: wait and refresh (still syncing), ask the person to
  share it again (files missing or changed), or ask QA to check the shared folder (two runs with the same ID).
  The original reason follows as "Details".

## Tests

- New unit tests:
  - `tests/unit/test_dashboard_run_files.py` (18 tests): failure labels, last error line, evidence, screenshot
    path checks, run folder, readable name, the zip's contents and its refusal of changed files, the Downloads
    folder.
  - `tests/unit/test_dashboard_setup_and_retry.py` (26 tests):
    - the `.env` writer: exact read-back, keeping other lines, refusals that never echo the value;
    - where each password comes from;
    - which runs and cases are retried;
    - flaky detection;
    - the update fingerprint and watch;
    - the second-start check.
- Updated `tests/integration/test_dashboard.py` for the new missing-folder message and Create folder button.
  The axe accessibility check also caught button labels that did not contain their visible text; they are fixed.
- ruff, ruff format and mypy (strict) pass.
- Unit tests plus the dashboard, template and example browser tests: 1,716 passed. 8 failed, and the same 8 fail
  on `main` on this machine (7 need Windows symlink rights; 1 is the offline git-tag template test). Run with
  `--basetemp` outside any git repository: on this machine pytest's default temp folder sits inside a git
  repository, which the framework's folder checks refuse. That alone makes 43 more tests fail on `main`.
- Checked by hand in the dashboard:
  - History buttons and failure reasons on real runs;
  - Share this run (zip held the report, run.json and the screenshot, and no trace);
  - on a throwaway copy of the example project:
    - the output folder chooser and the passwords form wrote the right `.env` lines;
    - the update banner appeared after an update;
    - a second start opened the running dashboard, and refused when the code had changed;
    - a failing sign-in run started its automatic retry, linked from the Run page, with both runs in History.

## Still open

| Item | Why | Proposal |
|---|---|---|
| Rename run folders to readable names | The run id is the key in the database, run.json and every synced copy; renaming would break import | Keep ids as folder names; readable names are on shared zips and in the dashboard |
| Move the work folder from the dashboard | Needs the history moved safely (back up, switch, restore before any run) | A guided "Move work folder" step, if testers need it |
| More plain-language run-start errors | Run-start errors come from the runner and already end with a next step; rewording them all is wider than this change | Go through them page by page with QA |

## Where AI fits next

The failure labels above are plain rules. The next step is an optional AI explanation on the same "Why cases
failed" panel:
- a short summary of the failure;
- a bug / flaky / setup label with its reason;
- a one-click draft bug report built from the shared zip.

It would only suggest; a person decides. The rules stay as the fallback when AI is off, and the tool works
fully without it. Before any data is sent, Abhishek needs to approve which data may be sent (never secrets
or traces; screenshots to be agreed) and which provider to use.
