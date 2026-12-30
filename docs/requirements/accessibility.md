# Accessibility

## Test requirements

- The standard is WCAG 2.2 level AA.
- `sta_fw.a11y.assert_accessible(page)` runs the axe-core script bundled with `axe-playwright-python`.
  It checks the tags `wcag2a`, `wcag2aa`, `wcag21a`, `wcag21aa` and `wcag22aa`. A failure lists each rule,
  its impact and the number of affected elements.
- Test each page object for sites we own. Run axe on every state of each dashboard page.
- For other sites, `known=` may list a failing rule ID. Explain each exception in a comment and report it to the
  site's owner.

  ```python
  # Example: the external site's search field has no label.
  assert_accessible(page, known=["label"])
  ```

- Framework tests cover a page with violations and a page that passes.
- Check keyboard paths, focus order and screen-reader wording by hand for each flow you add.

## Dashboard design rules

- The dashboard and HTML run report use `system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial,
  sans-serif` for text. Use `ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace` for run IDs,
  paths and command or diagnostic text. Use installed system fonts and inline icons. Opening a screen or the
  report must make no font file requests. The Allure report uses its own styles.
- Set typography in the dashboard's shared stylesheet and the HTML report's stylesheet. Use 16 px for body
  text, at least 14 px for all text, a 28/22/18 px heading scale, and about 1.5 line height for body text.
- Use the 4/8/12/16/24/32 px spacing scale for section gaps, labels and controls, buttons, and table cells.
  Group related controls and let groups wrap on narrow screens. Give each dashboard area one filled primary
  button where it has a primary action. Use outline buttons for secondary actions.
- Use `#1e40af` as the theme colour. Quasar's focus overlay lightens a focused button. With a lighter blue such
  as `#1d4ed8`, white text on that button reaches only 4.23:1 contrast.
- Hide Quasar's loading bar because it has no accessible name. Use the polite status line for progress feedback.
- Use `header`, `nav` and a single `main` landmark. Put the skip link first in the tab order. Give each page
  one title with `role="heading"` and `aria-level="1"`. Keep headings in order.
- Make every action work by keyboard. Make all information available without hovering. When an action uses
  dragging, offer another way to do it (2.5.7).
- Keep targets at least 24 by 24 CSS pixels (2.5.8). Give each focusable element a visible 3 px outline when it
  has keyboard focus (`:focus-visible`). Keep sticky UI from covering it.
- Check library default colours. Text needs a contrast ratio of at least 4.5:1. Large text and UI parts need
  at least 3:1. Check the focused state of every control too.
- Show status in text. Announce refreshed data in a polite `role="status"` region on each page. Keep focus on
  the current control while it remains available.
- Respect `prefers-reduced-motion` and set the page's `lang` attribute.
- Use native tables with captions and `th` headers with `scope`. Let tables scroll sideways without clipping.
  At a viewport width of 320 px, the table can scroll while the rest of the page fits. Label each independently
  scrolling region and make it focusable to avoid the axe `scrollable-region-focusable` violation.
- Show the time zone in the text for a date or time. Use a `<time datetime>` element with a UTC instant in
  `datetime`.

| Page | Requirements |
|---|---|
| Setup | Shows `OK`, `Warning` and `Failed` as text in a native results table. Passes axe at 320 px. In "Passwords and keys", Change moves focus to the password box, and Save or Cancel returns it to Change. Each box is a password field named by its secret, the environments that use it and its state ("Not set" or "Type a new value"); the dots for a saved value are hidden from screen readers. |
| Cases | Reference key, reference value, app and last result use native selects. Tags use a checkbox fieldset. |
| Run | If the focused Stop button disappears when a run ends, focus moves to the Run heading. "Open run report" is a button that appears beside the "See it in History" link once the report exists; it does not take focus when it appears. |
| Insights | When paging is needed (over 50 rows), a polite status line between Previous and Next announces the row range. |
| History | The status line announces run ranges. The pager appears when there are more than 20 runs. "Results for <project name>" is plain text under the heading. A run's missing-tests note and the other-project problem are plain text in reading order. A section that opens ("Why cases failed", "Technical details", "Saved browser recordings") shows an arrow, pointing down once it is open; screen readers skip the arrow and announce the state. |
| Switch project | Busy buttons use `aria-disabled` so focus stays. Opening a folder from the list moves focus to the Folders heading. Choosing a project moves focus to its confirmation heading; Cancel returns it to Folder path. |

- **Cases.** Use expansion buttons with `aria-expanded` and separate selection checkboxes. NiceGUI's tickable
  tree lacks checkbox roles and only its first node is reachable with Tab. Each native `<select>` uses a
  `<label for>`. Each checkbox names its level or case. A variant's checkbox names its case. A partly selected
  level has `aria-checked="mixed"`.
- **Review run.** Cases and History use this panel. Focus moves to its heading when it opens. Environment
  and Browser use native `<select>` elements and Cases at once uses a number input, each with a `<label for>`. A
  keyboard user can start a run in the summary and stop it on Run. "Show the browser while cases run" is a
  checkbox named by its own label, and the notes below are plain text in reading order saying what the visibility
  and browser mode choices mean. When Sign-in profile is chosen, "Open sign-in browser" is an outline button with
  a polite `role="status"` status line beside it. Controls disabled by My browser or by an open sign-in browser
  keep their labels.
- **Waiting for you.** Every page shows this notice while a case waits for a person. It is a `section` named by its
  "Waiting for you" heading (level 2, before the page's own heading), with a level 3 heading per case. A
  `role="alert"` line announces it when it appears. The blocker and what to do are text, not colour alone; the
  amber border is only emphasis. The screenshot has alt text. Continue (filled) and Fail this case (outline) are
  buttons, each followed by a polite status line for its result. The browser tab title starts with
  "Waiting for you - " so the waiting state also shows on the taskbar.
- **Insights.** A keyboard user can open the cases behind a number in the table.
- **History.** The pager shows `Page X of Y` between Previous page and Next page.
  A keyboard user can open, confirm and close the Clean up and re-run panels.
- **Share this run.** The panel is a `section` named by its "Share this run" heading (level 4), and focus moves to
  that heading when it opens. Screenshots and Browser recordings are checkboxes named by their own labels. The
  recordings warning appears in a polite `role="status"` line when that box is ticked. Cancel and a saved zip
  close the panel and return focus to "Share this run". Passes axe at full width and at 320 px.

## Why it is this way

- NiceGUI supports the local dashboard's keyboard and axe requirements. If it cannot meet them, use Jinja2
  and htmx.
- axe-core is a widely used open-source rule engine with a policy against false positives. It runs in the same
  Playwright page as the functional tests.
- The axe-core maintainers estimate that automated checks find about half of WCAG issues. Automation can miss
  keyboard and screen-reader issues.
