# Automation framework (`st-automation-fw`)

`st-automation-fw` is an installable Python package for testing app workflows through their UI and APIs.
Import it as `sta_fw` or use the `sta-fw` command. The local dashboard is the usual way to run cases. Colleagues
share completed runs through the configured output folder.

## Quick start

Install uv and Git as in [step 1 of Set up a client project](#set-up-a-client-project). uv manages Python 3.15 for
the framework and client projects.

| Target | Setup |
|---|---|
| Windows 11 or Windows Server 2019 and later | Use `start.cmd` in a client project |
| Linux runners on Debian 12/13 or Ubuntu 22.04/24.04/26.04 | `uv run playwright install --with-deps chromium` |
| macOS | Use `./start.sh` in a client project |

Run these commands from the framework checkout. On Linux, add `--with-deps` to install Chromium's system libraries.

```bash
uv sync
uv run playwright install chromium
```

### Try the example project

The [example project](example/) uses the `sta-fw new-project` template and loads the framework from this checkout.
It provides an end-to-end check against public practice sites.

Copy `example/.env.example` to `example/.env`. The file supplies the practice login that
`the-internet.herokuapp.com` displays on its sign-in page.

| Effect | Working directory | Command |
|---|---|---|
| Run cases directly. SQLite recording is off by default. | `example/` | `uv run pytest --env public` |
| Record and publish the smoke suite. | Repository root | `uv run sta-fw run --project example --suite smoke --env public` |

See the [usage guide](src/sta_fw/template/docs/guide.md#results) for report locations.

### Open the dashboard

```bash
uv run sta-fw dashboard --project example
```

Replace `example` with your project folder. The command prints `http://127.0.0.1:<port>/`, starts the dashboard,
and opens it in the browser by default.

| Option | Behavior |
|---|---|
| `--port N` | Uses port 1024 to 65535. The default, `0`, picks a free port. |
| `--no-browser` | Prints the address and runs the server without opening a browser window. |

The dashboard pages are Setup, Cases, Run, History and Insights. **Switch project** opens another client project
when the dashboard was started by a project's launcher.

### Sign-ins that need a person

Runs show the browser by default (`show_browser: true` in `automation.yaml`). When a site asks for a captcha, a
Cloudflare check, a one-time code or a passkey, an app action that calls `wait_until_signed_in` hands the browser
to a person: a desktop notification appears, the app's browser tab is selected and every dashboard page shows
**Waiting for you** with **Continue** and **Fail this case**. The case time limit stands still meanwhile. A run with
a hidden browser fails such a case at once with "Needs a person". The finished sign-in is saved in the local work
folder and reused until it stops working. See
[Sign-ins that need a person](docs/requirements/framework.md#sign-ins-that-need-a-person) and the
[usage guide](src/sta_fw/template/docs/guide.md#sign-ins-that-need-a-person).

### Browser modes

A run uses one of three browsers, chosen per project, per suite or per run in **Review run**:

| Mode | Cases run in | Sign-ins |
|---|---|---|
| Clean browser (default) | A fresh browser, in parallel | Saved sign-ins |
| Sign-in profile | A fresh browser, in parallel | Copied at run start from a browser profile a person signs into from the dashboard |
| My browser | The person's own Edge or Chrome through the Playwright Extension, one case at a time | The person's own |

Sign-in sessions live in the work folder, or in a git-ignored `.sessions/` folder in the project with
`session_folder: project`. See [Browser modes](docs/requirements/framework.md#browser-modes).

## Set up a client project

Tests live in a client project: a separate Git repository per product, created from a framework release. Do this
once per product.

1. **Install uv and Git** from their official sources. uv installs Python 3.15 for the project, so Python itself
   needs no separate install. Open a new terminal afterwards so both are on `PATH`.
   For an existing client project, the launcher offers to install uv if missing and Git on Windows.

   | System | uv ([installation docs](https://docs.astral.sh/uv/getting-started/installation/)) | Git ([downloads](https://git-scm.com/downloads)) |
   |---|---|---|
   | Windows (PowerShell) | `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 \| iex"` | `winget install --id Git.Git -e --source winget` |
   | Windows (WinGet) | `winget install --id=astral-sh.uv -e` | as above |
   | Linux or macOS | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | Debian or Ubuntu: `sudo apt-get install git`; Fedora or RHEL: `sudo dnf install git`; macOS: `xcode-select --install` |

   Check both with `uv --version` and `git --version`.
2. **Create the project** from a framework checkout. During the development phase new projects load the framework
   from a local checkout: uv cannot install it from the release tag yet, because this repository uses Git's
   SHA-256 format and uv supports only SHA-1.

   ```bash
   git clone https://github.com/SecureTraces-LLC/st-automation-fw
   cd st-automation-fw
   uv run sta-fw new-project ../shop-tests --framework-path .
   cd ../shop-tests
   git init
   ```

   Keep the framework checkout beside the project: the project names it by a relative path. The project starts
   with a sample API app, two cases and a smoke suite.
3. **Name the project** in `automation.yaml`. The name appears in the dashboard and on reports.

   ```yaml
   name: Shop
   default_environment: qa
   ```

4. **Describe your apps** for each environment in `environments/<env>.yaml`, with each app's address and the
   names of the secrets it needs. Values never go in this file. See
   [Configure the project](src/sta_fw/template/docs/guide.md#configure-the-project) for every key.

   ```yaml
   production: false
   apps:
     shop:
       ui_url: https://qa.shop.example.com
       api_url: https://qa-api.shop.example.com
       secrets: [SHOP_USERNAME, SHOP_PASSWORD]
   ```

5. **Set secret values** locally. Copy `.env.example` to `.env`, list the same names in both, and put the values
   only in `.env`, which Git ignores. In CI, set them as protected environment variables instead.

   ```bash
   cp .env.example .env
   ```

6. **Choose the shared output folder** so the team sees each other's runs. Each person sets it in their own
   `.env`, because the path differs per machine, for example a OneDrive or network folder. Without it, runs are
   published to `<Documents>/sta-fw` on that machine only.

   ```text
   STA_FW_OUTPUT_FOLDER=/path/to/shared/sta-fw
   ```

7. **Start it.** Run `./start.sh` on Linux or macOS or `start.cmd` on Windows. The launcher offers to install uv
   if missing and Git on Windows. It creates `uv.lock` if it is missing, installs the locked packages and Chromium,
   and opens the dashboard. On **Setup**, every check should read OK; use the **Fix** buttons for missing tools
   such as Bun and Allure. Without the launcher, for example in CI or as a coding agent, follow the
   [manual steps](src/sta_fw/template/docs/guide.md#set-up-and-run-the-sample); `uv run --locked sta-fw check`
   prints the same checks and exits with 1 when one fails.
8. **Commit the project** with `uv.lock`. The lock pins the framework commit and every dependency, so all
   machines run the same versions. To upgrade, raise the framework version in `pyproject.toml`, change the tag,
   and run `uv lock`.

Teammates then clone the project, create their own `.env` (steps 5 and 6) and run the launcher.

Each project includes a [usage guide](src/sta_fw/template/docs/guide.md) for people and AI agents who write cases,
agent files that point AI coding assistants to it, and a [running guide](src/sta_fw/template/docs/running.md)
for people who only run tests and read results, such as product managers.

## Write and run a first case

Follow the guide's [sample setup](src/sta_fw/template/docs/guide.md#set-up-and-run-the-sample) to serve the local
health endpoint for the two sample cases. Add this action to the `ExampleAPI` class in `apps/example_api/actions.py`.
`uv run --locked sta-fw catalogue` lists it with the other reusable actions.

```python
    def is_ready(self) -> bool:
        """Check whether the health endpoint reports readiness."""
        return self.health_status() == "ready"
```

Add a case in `workflows/service/readiness/test_status.py` and a title docstring in the new workflow's
`__init__.py`. The fixture name `example_api` comes from the app folder.

```python
"""Check service readiness."""

import pytest
from apps.example_api.actions import ExampleAPI

from sta_fw import step


@pytest.mark.case_id("SVC-3")
@pytest.mark.read_only
def test_service_is_ready(example_api: ExampleAPI) -> None:
    """The service reports readiness through its API."""
    with step("Read service readiness"):
        assert example_api.is_ready()
```

Add `service/readiness` to `include` in `suites/smoke.yaml`, then run the suite from the client project.

```bash
uv run --locked sta-fw run --suite smoke --env qa
```

To run it from the dashboard, open `uv run --locked sta-fw dashboard`. In **Cases**, choose **Run suite**
for Smoke, select `qa` and choose **Start run**. In **History**, choose **Open run report** to see the case
and its steps. See the guide for [selection, recording and run folders](src/sta_fw/template/docs/guide.md#select-and-run-cases).

## Commands

Run these commands from a client project. Use `uv run --locked` if you use its uv-managed environment.

| Command | What it does |
|---|---|
| `sta-fw run --suite NAME --env ENV` | Runs and publishes an unattended test suite |
| `sta-fw run --selection FILE --env ENV` | Runs and publishes the variants listed in a selection file |
| `sta-fw catalogue` | Lists reusable app actions and their docstrings |
| `sta-fw check` | Prints readiness checks |
| `sta-fw check --fix` | Offers available tool installs in a terminal. See [Setup fixes](docs/requirements/framework.md#setup-fixes) |

Add `--parallel N` to override the worker limit for an unattended run, `--show-browser` or `--hide-browser`
to override `show_browser`, and `--browser-mode` to override `browser_mode`. Hide the browser for a run nobody watches, so a sign-in that needs a person fails at
once instead of waiting. The CLI prints each finished variant and
the final summary without opening the dashboard.

Run these commands from the framework repository root.

| Command | What it runs |
|---|---|
| `uv run pytest` | The test suite on Linux or Windows |
| `uv run pytest -n auto` | The test suite in parallel |
| `uv run pytest -m "not browser and not integration"` | Unit tests without a browser or package build |
| `STA_FW_NETWORK_TESTS=1 uv run pytest -m network` | The example's smoke suite against the live practice sites |

## Stack

| Part | Tools |
|---|---|
| Language | Python 3.15+ with uv |
| Test runner | pytest 9 and pytest-xdist 3.9.0 for parallel runs |
| Packaging | `uv_build`. See [pyproject.toml](pyproject.toml) for dependency pins |
| UI | Playwright, started by the framework |
| API | httpx |
| Configuration and contracts | YAML validated by pydantic |
| Accessibility | axe-core through axe-playwright-python |
| Waiting on other apps | tenacity through `eventually()` |
| Test data | Faker with a seed per case |
| Dashboard | NiceGUI |
| Reports | Jinja2 for HTML. Optional Allure export uses `allure-python-commons` and Allure 3 on Bun |
| Quality | ruff for lint and format, mypy in strict mode, pre-commit |

## Layout

```text
st-automation-fw/
├── LICENSE                   # Apache License 2.0
├── docs/
│   └── requirements/        # framework, security and accessibility requirements
├── example/                  # example project
├── src/sta_fw/
│   ├── __init__.py           # package metadata and public exports
│   ├── a11y.py               # accessibility checks
│   ├── allure_export.py      # Allure reports for published runs
│   ├── apps.py               # App base class, app fixtures and one browser per worker
│   ├── backup.py             # local history backup and restore
│   ├── backup_files.py       # backup names, errors and shared file and header helpers
│   ├── backup_restore.py     # restore the best usable backup into a fresh work folder
│   ├── base_page.py          # page object base class
│   ├── blockers.py           # names captchas, browser checks, codes and passkey prompts on a page
│   ├── browser_modes.py      # Clean browser, Sign-in profile and My browser, and the session folder
│   ├── case_timeout.py       # case time limit
│   ├── catalogue.py          # case catalogue collection in a child process
│   ├── cleanup.py            # removal of old local and published run folders
│   ├── cleanup_claims.py     # temporary folders that let interrupted cleanup resume
│   ├── cli.py                # sta-fw: new-project, dashboard, run, catalogue, check
│   ├── config.py             # automation.yaml and environment files
│   ├── dashboard/            # request guard and one module per NiceGUI page
│   │   ├── sources.py        # shared page checks
│   │   ├── project_switch.py # folder list and launcher hand-off for Switch project
│   │   └── display.py        # shared formatting
│   ├── database.py           # SQLite history, connections and schema upgrades
│   ├── desktop.py            # whether a browser window can show, and desktop notifications
│   ├── files.py              # atomic writes and size-bounded reads
│   ├── folders.py            # work and output folder checks
│   ├── git_revision.py       # the project's git commit and whether it has changes
│   ├── handover.py           # cases that wait for a person and the dashboard's Continue and Fail
│   ├── hookspecs.py          # pytest hooks for step start, step finish and case finish
│   ├── markers.py            # case markers, titles, catalogue entries and sorting
│   ├── masking.py            # text masking
│   ├── plugin.py             # pytest report header, --env and project loading
│   ├── processes.py          # child process tree control
│   ├── project_template.py   # copies the template for new-project
│   ├── publish.py            # run staging, publishing and import
│   ├── published_run.py      # run.json model and validation
│   ├── recorder.py           # history writer for runs, results and steps
│   ├── recorder_events.py    # recording events: fallback files and writing events to history
│   ├── recorder_plugin.py    # pytest wiring for --record and --run-id
│   ├── records.py            # in-memory case records
│   ├── reports/              # template for report.html
│   ├── run_claims.py         # work folders this process has claimed for its runs
│   ├── run_outcome.py        # a run's final state from its counts and pytest's exit code
│   ├── run_progress.py       # run progress from the history
│   ├── run_request.py        # run request, blocking checks, run environment and pytest command
│   ├── runlock.py            # lock for one recorded run per work folder
│   ├── runner.py             # start, stop and finalise runs
│   ├── runs.py               # run IDs and run folders
│   ├── saved_sign_ins.py     # saved sign-ins per app and environment in the session folder
│   ├── schema/               # numbered SQL files for creating and upgrading history
│   ├── secrets.py            # secret lookup and the Secret type
│   ├── sign_in_browser.py    # the sign-in browser the dashboard opens for the Sign-in profile
│   ├── selection.py          # case selection from suites and selection files
│   ├── selection_plugin.py   # pytest wiring for --selection
│   ├── setup_checks.py       # checks shared by Setup and sta-fw check
│   ├── setup_fixes.py        # Bun and Allure fixes for Setup and sta-fw check --fix
│   ├── steps.py              # step(), failure screenshots, and filenames for screenshots and traces
│   ├── steps_plugin.py       # pytest wiring for steps, outcomes and the case-finished hook
│   ├── template/             # project files copied by new-project
│   ├── testdata.py           # data() files and the seeded fake fixture
│   ├── testdata_plugin.py    # pytest wiring for --seed, data and fake
│   ├── tools.py              # Bun and Allure discovery for Setup and reports
│   ├── waiting.py            # eventually() for waiting on other apps
│   └── waiting_plugin.py     # pytest wiring for eventually() defaults
└── tests/
    ├── conftest.py           # browser page fixture and per-test work and output folders
    ├── unit/                 # unit and browser tests for the package
    └── integration/          # wheel build and pytest runs on sample projects
```

## Documentation

- [Framework requirements](docs/requirements/framework.md)
- [Security requirements](docs/requirements/security.md)
- [Accessibility requirements](docs/requirements/accessibility.md)

## License

Licensed under the [Apache License 2.0](LICENSE).

---

Developed by [SecureTraces](https://github.com/SecureTraces-LLC).
