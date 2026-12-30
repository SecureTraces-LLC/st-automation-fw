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
   engineers which ones you need. You enter them on the dashboard's **Setup** page (see
   [Enter passwords on Setup](#enter-passwords-on-setup)), or set them once as user environment variables on
   your computer. Environment variables keep working when you replace the project folder with a newer copy.
   Never share these values in chat or email.

## Start the dashboard

Open the project folder and double-click `start.cmd` on Windows. On Linux or macOS, run `./start.sh` in a
terminal in that folder.

The first start downloads Python, the test framework and a browser. This takes a few minutes. Later starts take
seconds. The dashboard then opens in your browser. Keep the launcher window open while you use it; closing the
window closes the dashboard.

On the **Setup** page, every check should read **OK**. If a tool is missing, choose its **Fix** button. If a check
fails for another reason, its "What to do" column says how to fix it; choose **Check again** afterwards.

### Enter passwords on Setup

**Passwords and keys** on the **Setup** page lists every password and key the test environments need, and which
environments use each one.

1. A name that is **Not set** has an empty box. Type the value, then choose **Save**.
2. A saved value shows as **Saved** with dots in place of the value. The dashboard never shows it again, even to
   you. To replace it, choose **Change**, type the new value and choose **Save**; **Cancel** keeps the saved
   value.
3. The value is saved only on this computer, in the project's `.env` file, which is never shared.

A name that says **Set by this computer's settings** comes from a user environment variable. Change it there, not
on Setup, because that value wins over the one Setup would save.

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
   **If tests fail, run them once more to see if they fail again** is not ticked unless your engineers turned it on.
   Tick it only when the cases are safe to repeat: tests that create orders or other records will create them
   again.
4. Fix anything listed under "Problems to fix before starting", then choose **Start run**.

The **Run** page shows each case as it runs and the step it is on. Choose **Stop** to end a run early. When the
run ends, **Open run report** opens its report as soon as the report is ready, and **See it in History** takes
you to the run in History.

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

Screenshots and browser recordings of failed cases then show your own browser, so they can hold your own sign-ins.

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

Open **History**. It shows "Results for" and the project's name, then each run: when it started, what ran, the
environment and the result counts.

- **Open run report** shows every case with its steps, how long each took, the failure message and a screenshot
  of the failure.
- **Open Allure report** opens a second, more detailed report when the team has Allure set up.
- **Run failed cases again** opens **Review run** with only the cases that failed or had errors. Choose
  **Start run** to run them again.
- **Share this run** saves the run as a zip file you can attach to an email or a chat. See
  [Share a run](#share-a-run).

### Why a test failed

**Why cases failed** lists each failed test with one sentence on what went wrong, for example
`Expected "Total 12", but the page showed "Total 10".`, and **Failed at** with the step it was on. On runs made on
this computer, **See screenshot** shows the page when it failed and **Open browser recording** replays the test.
**Technical details** is closed at first; it holds the test's ID and the full error for the person who maintains
these tests.

If a test failed and then passed when it ran again, History says the problem may come and go. If it keeps
happening, tell the person who maintains these tests.

A run can say that some of its tests "are no longer in this project". Those tests were deleted or renamed after
the run. You can still read their results, but they cannot be run again from here. A shared run from a project
with another name is not shown; open that project to see it.

### Share a run

1. Choose **Share this run** on the run in History.
2. The report is always included. **Screenshots** is ticked. **Browser recordings** is not ticked and shows only
   for runs made on this computer.
3. Choose **Save zip file**. The dashboard says where it saved the file, normally your Downloads folder.

The file may include sensitive data, such as customer details. Share it only with people who should see it.
Recordings can include a live sign-in: someone who has the file could use that account. Tick **Browser
recordings** only when a developer you trust asks for them.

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

Tell the person who maintains these tests which run and test failed: give the run's date and time from History
and the sentence under the test's title. The easiest way is **Share this run**, which makes a zip with the
report and its screenshots. Leave **Browser recordings** unticked unless a developer you trust asks for them;
they can contain passwords and cookies.

## Getting a newer version of the tests

When the engineers change cases, get the new project folder: pull the repository, or replace your copy with the
new shared copy. Replace the whole folder instead of copying over it, so deleted cases do not linger, and keep your
`.env` file if you use one. If `session_folder` is `project`, keep the `.sessions` folder too, or everyone signs in
again. Your run history is stored outside the project folder, so it stays. The next start of the launcher installs
anything that changed.
