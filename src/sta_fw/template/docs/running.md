# Running tests

This page is for anyone who runs the tests and reads the results, such as a product manager or a manual tester.
It needs no programming. Engineers who write cases use [the usage guide](guide.md).

## Before the first run

Do this once per computer.

1. **Install uv.** The launcher offers to install it if it is missing, so you can skip this step. To install it
   yourself, follow [uv's installation page](https://docs.astral.sh/uv/getting-started/installation/).
2. **Install Git.** On Windows the launcher offers to install it with WinGet. On Linux and macOS, install it from
   [git-scm.com](https://git-scm.com/downloads). The launcher uses Git to download the framework.
3. **Get the project folder.** Either clone the project's repository, or copy the project folder your engineers
   share. Copy it to a folder on your own computer, not into OneDrive or a network folder.
4. **Get the secret values** your team uses for the test environments, such as test account passwords. Ask the
   engineers which names you need. Put them in a file named `.env` in the project folder, one `NAME=value` per
   line, or set them once as user environment variables on your computer. Environment variables keep working
   when you replace the project folder with a newer copy. Never share these values in chat or email.

## Start the dashboard

Open the project folder and double-click `start.cmd` on Windows. On Linux or macOS, run `./start.sh` in a
terminal in that folder.

The first start downloads Python, the test framework and a browser. This takes a few minutes. Later starts take
seconds. The dashboard then opens in your browser. Keep the launcher window open while you use it; closing the
window closes the dashboard.

On the **Setup** page, every check should read **OK**. If a tool is missing, choose its **Fix** button. If a check
fails for another reason, its "What to do" column says how to fix it; choose **Check again** afterwards.

## Open another project

If you have more than one test project, you can switch without finding the other project's launcher.

1. Choose **Switch project** at the top of the dashboard. It lists the folders next to this project; test
   projects come first and say "(test project)".
2. Choose a folder to look inside it, or **Up one folder** to go back. You can also paste a path into
   **Folder path** and choose **Show folders**.
3. Choose the project, check its name and folder, then choose **Open project**.

This dashboard closes. The launcher window gets the other project ready and opens its dashboard in a new tab. You
can close the old tab. Wait for a run to end, or stop it, before you switch.

## Run tests

1. Open **Cases**.
2. To run a named group, find it under **Suites**, such as Smoke, and choose **Run suite**. To run particular
   cases, tick them in the list, or choose **Select all shown** after filtering, then choose **Run selected**.
3. In **Review run**, choose the **Environment**, such as `qa`. **Cases at once** sets how many cases run in
   parallel; the default is fine. Leave **Show the browser while cases run** ticked when you are at the computer,
   so you can finish a sign-in step if one needs you.
4. Fix anything listed under "Problems to fix before starting", then choose **Start run**.

The **Run** page shows each case as it runs and the step it is on. Choose **Stop** to end a run early.

### Choose the browser

**Browser** in **Review run** picks the browser the cases use. Your engineers set the usual choice; keep it unless
they ask otherwise.

| Browser | What the cases use | What you do |
|---|---|---|
| Clean browser | A fresh browser. Cases run in parallel | Nothing |
| Sign-in profile | A fresh browser that starts with the sign-ins of a browser profile. Cases run in parallel | Sign into the profile once, as below |
| My browser | Your own Edge or Chrome, with the sign-ins you already have there. One case at a time | Approve the connection, as below |

Sign-in profile:

1. In **Review run**, set **Browser** to **Sign-in profile** and choose **Open sign-in browser**. A browser opens
   with a tab for each app.
2. Sign into each app, then close that browser. It keeps the sign-ins for later runs.
3. Choose **Start run**. A run cannot start while the sign-in browser is open.

My browser:

1. Once, install the
   [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)
   in your Edge, or in Chrome if your engineers set the project to Chrome.
2. Open Edge yourself before you start the run. A run never opens it.
3. Start the run. When the first case starts, the extension opens a tab in Edge that asks to connect. Choose
   **Allow** within 5 minutes.
4. The run's tabs open in a tab group named "Automation: <project name>" and close when their case ends. Your own
   tabs stay open.

Screenshots and trace files of failed cases then show your own browser, so they can hold your own sign-ins.

#### If My browser does not connect

| The case fails with | What to do |
|---|---|
| "Open Edge first: My browser uses the Edge you already have open" | Open Edge. The next case in the run tries again by itself. |
| "Could not connect to your Edge" and "did not connect within" | Nobody chose **Allow** within 5 minutes. Close every tab the extension opened, start the run again, and choose **Allow** on the new tab. **Allow** on a tab left from an earlier run does nothing, because each run makes a new connection. |
| "Could not connect to your Edge" with another reason | Check that the extension is installed in the browser profile the run uses. That is your main profile unless your engineers set another. Then start the run again. |

After a failed connection, every case left in that run fails with the same message, so start a new run.

### When a case waits for you

Some sites ask for more than a password: a code sent by email or text message, a code from an authenticator app,
a passkey or security key, or a "prove you are human" check. The tests never do these themselves. When one shows
up, the case waits for you:

1. A notification appears on your desktop, and every dashboard page shows **Waiting for you** with a picture of
   the page. The dashboard's tab title starts with "Waiting for you". The browser window may stay behind other
   windows; on Windows its taskbar button flashes until you switch to it.
2. Finish the step in that browser window, for example type the code from your email. Never type the code into
   the dashboard.
3. The case goes on by itself. If it does not, choose **Continue**. To give up on the case, choose
   **Fail this case**.

The case's time limit stands still while it waits; other cases keep running. After 30 minutes without an answer
the case fails. If the browser is hidden, such a case fails at once with "Needs a person". The next cases and
runs reuse the finished sign-in until the site signs it out.

## Read the results

Open **History**. Each run shows when it started, what ran, the environment and the result counts.

- **Open run report** shows every case with its steps, how long each took, the failure message and a screenshot
  of the failure.
- **Open Allure report** opens a second, more detailed report when the team has Allure set up.
- **Run failed cases again** opens **Review run** with only the cases that failed or had errors. Choose
  **Start run** to run them again.

**Insights** shows pass rates by area, workflow, app, tag and reference, and the cases behind each number.

| Status | Meaning |
|---|---|
| Passed | The case did everything it checks. |
| Failed | A check did not hold, for example a page showed the wrong value. This often points to a product bug. |
| Error | The case could not finish, for example a page did not load or test data was missing. This often points to a test or environment problem. |
| Skipped | The case decided not to run, for example because it does not apply to this environment. |
| Stopped | The run was stopped before the case finished. |
| Not run | The run ended before the case started. |

## When something fails

Tell the engineers which run and case failed: give the run's date and time from History and the case title and ID
from the run report, and attach the run report's screenshot if it helps. Do not send trace files; they can contain
passwords and cookies.

## Getting a newer version of the tests

When the engineers change cases, get the new project folder: pull the repository, or replace your copy with the
new shared copy. Replace the whole folder instead of copying over it, so deleted cases do not linger, and keep your
`.env` file if you use one. If `session_folder` is `project`, keep the `.sessions` folder too, or everyone signs in
again. Your run history is stored outside the project folder, so it stays. The next start of the launcher installs
anything that changed.
