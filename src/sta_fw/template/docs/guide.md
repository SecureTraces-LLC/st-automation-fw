# Using sta-fw in a project

A project is a separate repo of UI and public API tests. People who only run tests and read results can use
[Running tests](running.md) instead of this guide. `sta-fw new-project` gives you a sample app, two
cases and a smoke suite. The Python 3.15 package is `st-automation-fw`, imported as `sta_fw`.

| Path | What goes there |
|---|---|
| `automation.yaml` | Project name and run defaults |
| `environments/<env>.yaml` | App addresses and secret names for one environment |
| `apps/<app>/actions.py` | The app's `App` subclass and reusable actions |
| `apps/<app>/pages/`, `apps/<app>/api.py` | Page objects for UI work and request functions for API work, as needed |
| `workflows/<area>/<workflow>/test_<scenario>.py` | Cases grouped by area, workflow and scenario |
| `suites/<name>.yaml` | Named groups of cases |
| `data/<env>/<name>.yaml` | Non-secret data for one environment |
| `.env.example`, `.env` | Names to set and the git-ignored local values file |

Put the title on the first nonempty docstring line in the area and workflow `__init__.py` files, the scenario's
test module and the case function. For example, `test_health.py` uses `"""Read the service health endpoint."""`.
The catalogue trims surrounding whitespace and caps titles at 200 characters. When it uses the name instead,
it removes the `test_` prefix from scenarios and cases, replaces underscores with spaces and capitalizes the
first character.

## Set up and run the sample

On Linux and macOS, have Git on `PATH`. From the project root, copy `.env.example` to `.env` (`cp .env.example .env` on
Linux or macOS, `copy .env.example .env` in Windows Command Prompt). The starter's `qa` environment needs
no secrets. Your team supplies any values your environment needs.

Run `./start.sh` on Linux or macOS or `start.cmd` on Windows. The launcher offers to install uv if missing
and Git on Windows. It creates `uv.lock` with `uv lock` on the first run if it is missing, then runs
`uv sync --locked`, installs Chromium if needed and opens the dashboard. Keep `uv.lock` in the client repo.

Without the launcher, for example in CI or as a coding agent, run the same steps by hand from the project root.
On Linux, add `--with-deps` to the Chromium install to get its system libraries.

```bash
uv lock                                        # only when uv.lock is missing
uv sync --locked
uv run --locked playwright install chromium
uv run --locked sta-fw check                   # every check should read OK
```

Runs write to a work folder and an output folder outside the project. See [Results](#results) for the defaults
and for `STA_FW_WORK_FOLDER` and `STA_FW_OUTPUT_FOLDER`, which override them.

In a separate terminal at the project root, serve the starter's static API and leave it running.

```bash
uv run --locked python -m http.server 8000 --bind 127.0.0.1 --directory apps/example_api/site
```

From the project root, try the smoke suite.

```bash
uv run --locked sta-fw run --suite smoke --env qa
```

If your project has the public practice sample apps, use `--env public` and the sample project's
`.env.example`. Its smoke suite uses The Internet and JSONPlaceholder instead of the local server.

When you no longer need the starter sample, remove all of its parts together, because every environment must list
every app and every suite entry must match a case:

- the `apps/example_api/` folder and its entry under `apps:` in each `environments/<env>.yaml`
- the `workflows/service/` folder and `data/qa/health.yaml`
- the `service/health` entry in `suites/smoke.yaml`, replaced by your own workflows

## Configure the project

The starter's `automation.yaml` sets `name` and `default_environment: qa`. These are the available keys.

| Key | Meaning |
|---|---|
| `name` | Required display name |
| `default_environment` | Environment for direct pytest when `--env` is omitted |
| `work_folder`, `output_folder` | Paths for run files. See [Results](#results). |
| `parallel_limit` | Default workers for CLI and dashboard runs, 1–32, default 4 |
| `tags`, `references` | Maps from allowed names to short descriptions |
| `eventually_within`, `eventually_every` | Polling budget and interval, default `60s` and `2s` |
| `case_timeout` | Case deadline, default `15m`. Durations use `s`, `m` or `h`. |
| `screenshots_on_failure` | Capture screenshots on failed steps, default `true` |
| `traces` | `failed` (default) or `all` |
| `allure_report` | Try to generate Allure, default `true` |
| `show_browser` | Show the browser windows during runs, default `true`. See [Sign-ins that need a person](#sign-ins-that-need-a-person) |
| `retry_failed_cases` | When tests fail in a dashboard run, run them once more to see if they fail again, default `false`. Leave it off for cases that create orders, tickets or other records, or that try a wrong password on purpose: a second run would do it again. Review run can still turn it on for one run |
| `flash_browser_window` | On Windows, flash the browser's taskbar button when a case waits for you, default `true` |
| `browser_mode` | `clean` (default), `sign_in_profile` or `my_browser`. See [Browser modes](#browser-modes) |
| `session_folder` | Where sign-in sessions live: `work` (default) or `project`. See [Browser modes](#browser-modes) |
| `my_browser`, `my_browser_profile` | The browser and profile that My browser uses, default `msedge` and `Default` |

Without `tags` the defaults are `smoke`, `regression`, `p1`, `p2` and `p3`. `read_only` and `no_screenshots`
are always available. Without `references` the key is `jira`. For example, `references: {site: Practice site page}`
allows `@pytest.mark.ref(site="The Internet /login")`. A custom map supplies the project's allowed names.

Every environment must list every app. Give each app the `ui_url`, `api_url` or both that its actions use.
`timeout_ms` defaults to `10000`. The starter's `environments/qa.yaml` is a complete API-only example.

```yaml
production: false
apps:
  example_api:
    api_url: http://127.0.0.1:8000
    secrets: []
```

In the public practice project, `the_internet` has `ui_url: https://the-internet.herokuapp.com` and
`secrets: [THE_INTERNET_USERNAME, THE_INTERNET_PASSWORD]`. List the same variable names in `.env.example`.
At run time, a nonempty process variable takes precedence over `.env`.

## Write an app

Run `uv run --locked sta-fw catalogue` to list every app and its public actions with docstrings. Reuse an
existing action when it fits. Each `actions.py` defines one `App` subclass. Cases get a fresh instance by
requesting the app folder name as a fixture, such as `example_api: ExampleAPI`. Apps never import each other.

Put HTTP calls in `apps/example_api/api.py`. This starter function takes the client supplied by `self.api`,
which uses that app's `api_url` and timeout.

```python
from httpx import Client, Response


def read_health(client: Client) -> Response:
    return client.get("/health.json")
```

Put operations in `actions.py` and give each action a one-line docstring. This is a starter action.

```python
from sta_fw import App

from .api import read_health


class ExampleAPI(App):
    def health_status_code(self) -> int:
        """Get the health endpoint's HTTP status code."""
        return read_health(self.api).status_code
```

### A UI app

This app is a shortened version of the public practice project's `the_internet` app. It drives the sign-in form of
`https://the-internet.herokuapp.com`. First list the app in each environment with its address and secret names:

```yaml
apps:
  the_internet:
    ui_url: https://the-internet.herokuapp.com
    secrets: [THE_INTERNET_USERNAME, THE_INTERNET_PASSWORD]
```

Put one page object per page in `apps/the_internet/pages/`. A page object subclasses `BasePage`, sets `path`
relative to the app's `ui_url`, and exposes locators as properties. Inspect the real page first and prefer
`get_by_role` and `get_by_label`. Pass `exact=True` when a shorter name could match more than one element;
otherwise Playwright stops with a "strict mode violation".

```python
# apps/the_internet/pages/login.py
from playwright.sync_api import Locator
from sta_fw.base_page import BasePage


class LoginPage(BasePage):
    path = "/login"

    @property
    def heading(self) -> Locator:
        return self.page.get_by_role("heading", name="Login Page", exact=True)

    @property
    def username(self) -> Locator:
        return self.page.get_by_label("Username", exact=True)

    @property
    def password(self) -> Locator:
        return self.page.get_by_label("Password", exact=True)

    @property
    def sign_in(self) -> Locator:
        return self.page.get_by_role("button", name="Login")

    @property
    def messages(self) -> Locator:
        return self.page.get_by_role("region", name="Messages", exact=True)
```

```python
# apps/the_internet/pages/secure.py
from playwright.sync_api import Locator
from sta_fw.base_page import BasePage


class SecurePage(BasePage):
    path = "/secure"

    @property
    def heading(self) -> Locator:
        return self.page.get_by_role("heading", name="Secure Area", exact=True)

    @property
    def sign_out(self) -> Locator:
        return self.page.get_by_role("link", name="Logout")
```

The actions use the pages. Each public method is an action that cases call, with a one-line docstring that
`sta-fw catalogue` shows.

```python
# apps/the_internet/actions.py
from sta_fw import App

from .pages.login import LoginPage
from .pages.secure import SecurePage


class TheInternet(App):
    def sign_in(self, *, wrong_password: bool = False) -> None:
        """Sign in with the practice account, or with a deliberately wrong password."""
        login = LoginPage(self).open()
        login.username.fill(self.secret("THE_INTERNET_USERNAME").reveal())
        password = self.secret("THE_INTERNET_PASSWORD").reveal()
        login.password.fill(password + "-wrong" if wrong_password else password)
        login.sign_in.click()

    def expect_signed_in(self) -> None:
        """Check that the secure area opened."""
        self.expect(SecurePage(self).heading).to_be_visible()

    def expect_sign_in_refused(self) -> None:
        """Check that the login form says the password is invalid."""
        self.expect(LoginPage(self).messages).to_contain_text("Your password is invalid!")

    def sign_out(self) -> None:
        """Sign out and check that the login form is shown again."""
        SecurePage(self).sign_out.click()
        self.expect(LoginPage(self).heading).to_be_visible()
```

| Member | What it gives you |
|---|---|
| `App.page` | The app's Playwright page. The browser context starts on first use with the app's `ui_url` as base URL. |
| `App.api` | An httpx client with the app's `api_url` as base URL and its timeout. |
| `App.expect(...)` | Waiting assertions such as `to_be_visible()` on a locator or the page, with the app's `timeout_ms`. Use `app.expect(locator)` in actions. |
| `App.secret(name)` | A `Secret` for one of the app's declared names. `.reveal()` returns the value. |
| `App.use_saved_sign_in(signed_in, url="/")` | Loads the app's saved sign-in, opens `url`, and returns `True` once the `signed_in` locator shows. |
| `App.wait_until_signed_in(signed_in, within=...)` | Waits for `signed_in`, hands the browser to a person when a sign-in step needs one, then saves the sign-in. |
| `BasePage(app)` | A page object on the app's page. `.open()` goes to `path` and returns the page object. |

For pages you own, add an accessibility check with `sta_fw.a11y.assert_accessible(page)`. `App.secret()`
restricts access to the app's declared names. `sta_fw.secret(name)` can read a name declared anywhere in the
selected environment. Read at run time and reveal only where the value is submitted, such as a form field or
header.

### Sign-ins that need a person

Many sites add a step after the password that code must not do: a captcha, a Cloudflare check, a code from an
email, a text message or an authenticator app, or a passkey. The framework never solves these. It saves a
sign-in once a person has finished it, and reuses it in later cases and runs until it stops working.

```python
# apps/crm/actions.py
from sta_fw import App


class Crm(App):
    def sign_in(self) -> None:
        """Sign in, reusing the saved sign-in while it works."""
        signed_in = self.page.get_by_role("button", name="Sign out")
        if self.use_saved_sign_in(signed_in, url="/home"):
            return
        self.page.goto(self.address("/login"))
        self.page.get_by_label("Email").fill(self.secret("CRM_USER").reveal())
        self.page.get_by_label("Password").fill(self.secret("CRM_PASSWORD").reveal())
        self.page.get_by_role("button", name="Sign in").click()
        self.wait_until_signed_in(signed_in)
```

`wait_until_signed_in` waits up to 20 s by default (`within=timedelta(...)` changes it). It hands the browser to a
person when the page shows a captcha, a browser check, a one-time code field or a passkey prompt, or when the
sign-in does not finish in time.

| Run | What happens when a person is needed |
|---|---|
| Browser shown (the default) | A desktop notification appears and every dashboard page shows **Waiting for you**. The browser selects the app's tab but may stay behind other windows; on Windows its taskbar button flashes. The person finishes the step in the browser; the case goes on by itself. **Continue** goes on without waiting; **Fail this case** fails it. The case time limit stands still meanwhile, up to 30 minutes. |
| Browser hidden | The case fails at once with `Needs a person: <what blocked it>`. |

Choose per run with **Show the browser while cases run** in **Review run**, or `--show-browser` and
`--hide-browser` on `sta-fw run`. Direct pytest shows the browser only with `--headed`.

Saved sign-ins live in the session folder (the work folder by default) under
`sign-ins/<environment>/<app>-<address hash>.json`. They hold live session cookies: never copy, share or commit
them. Delete the `sign-ins` folder to sign every app out. A case that tests the sign-in page itself does not call
`use_saved_sign_in`, so it starts signed out.

`self.address("/login")` makes the path absolute from the app's `ui_url`. Use it, or a page object's `open()`,
instead of a bare path, so the action also works with My browser.

### Browser modes

Choose the browser that fits the suite. Set the project default with `browser_mode` in `automation.yaml`, a
suite's own default with `browser_mode` in its suite file, or pick one for a run under **Browser** in **Review
run** (or `--browser-mode` on `sta-fw run`).

| Mode | Use it when | What the cases get |
|---|---|---|
| Clean browser (`clean`, default) | Most suites | A fresh browser and the saved sign-ins above. Cases run in parallel |
| Sign-in profile (`sign_in_profile`) | A sign-in needs a person every time it is saved fresh, such as single sign-on with a security key | A fresh browser that starts with the sessions of a browser profile you sign into once. Cases run in parallel |
| My browser (`my_browser`) | A quick check with the sessions you already have in Edge or Chrome | Your own browser, through the Playwright Extension. One case at a time |

Sign-in profile:

1. In **Review run**, set **Browser** to **Sign-in profile** and choose **Open sign-in browser**. A browser opens
   with a tab for each app.
2. Sign into each app, then close that browser. The profile keeps the sessions.
3. Start runs as usual. A run cannot start while the sign-in browser is open. When a session expires, the app
   signs in again, and a step that needs you is handed to you as above.

My browser:

1. Install the [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)
   in the Edge or Chrome profile you want to use. Set `my_browser: chrome` for Chrome, and `my_browser_profile`
   when it is not the default profile.
2. Open the browser yourself (a run never starts it), start the run, and choose **Allow** within 5 minutes when
   the extension asks to connect. When it does not connect, see
   [If My browser does not connect](running.md#if-my-browser-does-not-connect).
3. The run's tabs open in a tab group named after the project and close when their case ends. Traces and
   screenshots of failed cases record your own browser, so they can hold your own sessions.

My browser is tested with Edge on Windows. Chrome, macOS and Linux use the same Playwright connection but are
not tested.

`session_folder: project` keeps the sessions in a git-ignored `.sessions/` folder in the project, so they survive
a reset of the work folder. Copying or syncing the project folder then copies them too; Setup warns when the
project is in OneDrive or on a network share.

## Write a case

Give each case one complete flow. Cover each business action and its check in a named `step()` block. Keep
selectors in page objects. Use `app.expect(locator)` to wait on UI state and `eventually()` to poll another
app. Never use sleeps. Keep cases independent and safe to run alone or in parallel.

| Marker | Example and purpose |
|---|---|
| `case_id` | `@pytest.mark.case_id("SVC-2")` assigns one unique, stable ID per case. Variants share it. |
| `ref` | `@pytest.mark.ref(site="The Internet /login")` links to one or more strings using configured keys. |
| `serial` | `@pytest.mark.serial("shared_account", order=1)` puts the same key on one worker. `order` is optional and unique within the key. |
| `timeout` | `@pytest.mark.timeout(90)` overrides the project's case deadline in seconds. |
| Tags | `@pytest.mark.smoke` takes no arguments. `no_screenshots` suppresses screenshots. |

Ask your team whenever a case ID, tag or reference has not been assigned. Use the assigned values.
Keep fixtures and test data case-local. Set up and clean up data through the app's UI or public API. Put
cleanup in fixture teardown or `finally` so a failed assertion still runs it. For example, after
`the_internet.sign_in()` the practice project can call `the_internet.expect_signed_in()` in `try` and
`the_internet.sign_out()` in `finally`.

The starter reads `data/qa/health.yaml` with `data("health")`. In the practice project, this case uses a
readable ID for each variant and polls the API after a browser action. `eventually()` returns when the check
returns a truthy value. Here the public posts already exist. In your workflow, poll for the state the first
app is expected to produce in the other app.

```python
import pytest
from apps.jsonplaceholder.actions import JsonPlaceholder
from apps.the_internet.actions import TheInternet

from sta_fw import eventually, step


@pytest.mark.case_id("POST-4")
@pytest.mark.smoke
@pytest.mark.ref(site=["The Internet /dropdown", "JSONPlaceholder /posts"])
@pytest.mark.parametrize("post_id", [1, 2], ids=["first-post", "second-post"])
def test_public_post_matches_option(
    the_internet: TheInternet, jsonplaceholder: JsonPlaceholder, post_id: int
) -> None:
    """A numbered dropdown option has a matching public post."""
    with step("Select and verify the dropdown option"):
        the_internet.select_option(post_id)
        the_internet.expect_selected_option(post_id)
    with step("Check for the matching post in the other app"):
        eventually(lambda: jsonplaceholder.post(post_id).id == post_id, within="20s", every="2s")
```

Use the `fake` fixture for generated input, for example `fake.uuid4()` as part of a unique test name. Each
case gets its own Faker seed. To replay it, rerun the same case with `--seed N`, using the seed shown in
pytest's failure output.

## Select and run cases

Use a suite for a repeatable group. The starter's `suites/smoke.yaml` selects the health workflow.

```yaml
name: Smoke
include:
  - service/health
```

`include` and optional `exclude` accept area, `area/workflow` and `area/workflow/scenario` paths, or maps
such as `{case: SVC-2}`, `{tag: smoke}` and `{ref: {site: "The Internet /login"}}`. Each entry must match
at least one case. A case must match an include and must be outside every exclude.

For exact variants, put pairs in a JSON selection file. For example, save
`[{"case_id": "SVC-2", "variant_id": ""}]` as `../health-selection.json`. Use an empty string for a case
without variants, or the parametrization ID for a specific variant.

| Run from the project root | Command |
|---|---|
| Record and publish a suite | `uv run --locked sta-fw run --suite smoke --env qa --parallel 2` |
| The same with the browser hidden | `uv run --locked sta-fw run --suite smoke --env qa --hide-browser` |
| Record and publish an exact selection | `uv run --locked sta-fw run --selection ../health-selection.json --env qa` |
| Run one starter case directly | `uv run --locked pytest --env qa workflows/service/health/test_health.py::test_health_endpoint_responds` |
| Run one public practice case directly | `uv run --locked pytest --env public workflows/content/posts/test_jsonplaceholder.py::test_known_comment_is_visible` |
| Open the local dashboard | `uv run --locked sta-fw dashboard` |

`sta-fw run` requires `--env` and one of `--suite` or `--selection`. Omit `--parallel` to use the project limit.
With direct pytest, use `--selection=FILE` if needed. Add `--record` to save history and publish. Without it,
pytest still runs the cases and can save screenshots and traces locally. Direct pytest uses pytest's exit codes.
Projects disable pytest's cache, so `--lf` is unavailable. To rerun failed cases from a recorded run, choose
**Run failed cases again** in **History**, review the selection and choose **Start run**.

| `sta-fw run` exit code | Meaning |
|---|---|
| `0` | Run passed |
| `1` | Run failed, errored, was interrupted or lost its output stream |
| `2` | Usage error or run could not start |
| `130` | Run stopped, for example with Ctrl+C |

| Dashboard page | What to do |
|---|---|
| Setup | Check tools, addresses, missing secret names and resolved run folders. |
| Cases | Select cases and choose **Run selected**, or choose **Run suite**. Review the environment, worker limit and whether to show the browser, then choose **Start run**. |
| Run | Follow case and step progress. Stop a run started by this dashboard if needed. |
| History | Open a finished run's reports and local traces. |
| Insights | Inspect pass rates and drill into cases by area, workflow, app, tag or reference. |
| Switch project | Open another test project on this computer with its own launcher. Needs a dashboard started by `start.cmd` or `start.sh`. |

## Results

In **History**, choose **Open run report** for the run. Read the failing case's steps, timings, message and
available screenshots. **Open Allure report** opens `allure/index.html` when Allure is enabled and generation
succeeds. Allure uses Bun and Allure 3. History shows the reason if generation fails.

| Folder | Default base and contents |
|---|---|
| Work | `<local app data>/sta-fw/<project>` holds `automation.sqlite`, local traces and `runs/<YYYY-MM>/<run-id>/` for run files and staging. On Linux the base is `$XDG_STATE_HOME` or `~/.local/state`. On Windows it is local app data. |
| Output | `<Documents>/sta-fw` holds published reports under `<project>/runs/<YYYY-MM>/<run-id>/` and history backups under `<project>/backups/`. |

`<project>` is the project name from `automation.yaml` made safe for a folder name, for example `Practice-tests`
for `Practice tests`. `sta-fw run` prints the run id, so a published report for a run in December 2026 is at
`<output folder>/<project>/runs/2026-12/<run-id>/report.html`, next to `run.json`, `artifacts/` with failure
screenshots and `allure/` when Allure is on. The run id also contains the machine name.

Find the resolved paths in **Setup**. Override them with `STA_FW_WORK_FOLDER` and `STA_FW_OUTPUT_FOLDER` in the
process environment or `.env`, or with `work_folder` and `output_folder` in `automation.yaml`.
Keep the folders separate and outside every Git worktree. Keep Work on a local disk outside synced folders.

Playwright traces are local ZIP files in the run's `traces/` folder under Work. `traces: failed` saves a trace
if the case has failed or errored when its browser fixture closes. `traces: all` saves traces from every case
that opened an app browser context. Traces may contain typed text, cookies and tokens. Keep them on the machine
that ran the case. `no_screenshots` leaves tracing active.

## Rules for every run

- Use only the app's UI or public API. Never connect to an app database, including for setup and cleanup.
- Agents never ask for, read, print or store real credentials. A person sets the values in the environment
  or `.env`. Keep secret values out of code, data, Git, logs, reports and chat.
- Production is read-only. With `production: true`, every selected case must have `read_only`. Apply that tag
  only to cases that change nothing. Get your team's approval before adding a production environment file.
- Never share, publish or commit traces or saved sign-ins. Use `no_screenshots` for cases that could display
  credentials.
- Never solve a captcha, a browser check, a code or a passkey prompt in code. Let a person finish it.
- Keep everything a run writes outside the repo. Keep custom logs, exports and fixtures that write files
  outside the repo too.

## Add a workflow end to end

1. Pick an environment and an assigned ID. Run `uv run --locked sta-fw catalogue` to find existing actions.
2. For example, add a readiness check in `workflows/service/readiness/test_status.py`. Add title docstrings
   to the area, workflow, scenario and case. Use the `example_api` fixture and its existing `health_status()`
   action in a `step()` block. Assert it equals `data("health")["status"]`.
3. With the sample API running, execute the new file with `uv run --locked pytest --env qa workflows/service/readiness/test_status.py`.
4. Add `service/readiness` to the smoke suite's include list, then run the suite from the CLI or refresh
   **Cases** and run it from the dashboard.
5. Open the report in **History** and check the new case's title, status and step. In an agent session, record
   what passed and any remaining work in the project's handoff.
