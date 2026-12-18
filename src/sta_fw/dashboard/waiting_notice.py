"""The notice on every dashboard page when a case waits for a person, with Continue and Fail."""

from __future__ import annotations

import base64
import logging
from pathlib import Path

from nicegui import run, ui

from sta_fw.dashboard.sources import PageSources, PageSourcesError, load_page_sources
from sta_fw.dashboard.widgets import TextTag, heading, status_line
from sta_fw.handover import Answer, WaitingCase, read_screenshot, waiting_cases, write_answer
from sta_fw.runs import run_files_dir

_LOG = logging.getLogger(__name__)
_POLL_INTERVAL_S = 1.0
TITLE_PREFIX = "Waiting for you - "
_HOW_TO = (
    "Finish this step in the browser window that came to the front. The case goes on by itself "
    "once it is done. If it does not, select Continue."
)


def _title_script(waiting: bool) -> str:
    # Re-applied on every poll: a page sets its own title after it loads.
    return (
        "(() => {"
        f" const prefix = {TITLE_PREFIX!r};"
        " const title = document.title;"
        f" if ({'true' if waiting else 'false'}) {{"
        "  if (!title.startsWith(prefix)) document.title = prefix + title;"
        " } else if (title.startsWith(prefix)) {"
        "  document.title = title.slice(prefix.length);"
        " }"
        "})()"
    )


def _case_name(case: WaitingCase) -> str:
    variant = f", version {case.variant_id}" if case.variant_id else ""
    return f"{case.case_title} ({case.case_id}{variant})"


class WaitingNotice:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self.sources: PageSources | None = None
        self.reading = False
        self.shown: tuple[tuple[str, str, str], ...] = ()

    def build(self) -> None:
        self.box = ui.element("section").classes("sta-waiting")
        self.box.set_visibility(False)
        self.timer = ui.timer(_POLL_INTERVAL_S, self.refresh)

    async def refresh(self) -> None:
        if self.reading or self.box.is_deleted:
            return
        self.reading = True
        try:
            if self.sources is None:
                self.sources = await run.io_bound(load_page_sources, self.project_root)
            cases = await run.io_bound(waiting_cases, self.sources.folders.work)
            screenshots: dict[tuple[str, str], bytes | None] = {}
            # With the start time, so a second wait of the same case shows afresh.
            keys = tuple((case.run_id, case.key, case.since.isoformat()) for case in cases)
            if keys != self.shown:
                for case in cases:
                    files_dir = run_files_dir(self.sources.folders.work, case.run_id)
                    screenshots[case.run_id, case.key] = (
                        await run.io_bound(read_screenshot, files_dir, case.key)
                        if case.has_screenshot
                        else None
                    )
        except PageSourcesError:
            # The page itself says what is wrong with the project or its work folder.
            return
        except Exception as exc:
            _LOG.warning("Reading the cases that wait failed: %s", type(exc).__name__)
            return
        finally:
            self.reading = False
        if self.box.is_deleted:
            return
        if keys != self.shown:
            self.shown = keys
            self.render(cases, screenshots)
        if keys or self.box.visible:
            self.box.client.run_javascript(_title_script(bool(keys)))
        self.box.set_visibility(bool(keys))

    def render(
        self, cases: list[WaitingCase], screenshots: dict[tuple[str, str], bytes | None]
    ) -> None:
        self.box.clear()
        if not cases or self.sources is None:
            return
        mask = self.sources.masker.mask_whole
        with self.box:
            title = heading("Waiting for you", 2)
            self.box.props["aria-labelledby"] = title.html_id
            count = "A case needs" if len(cases) == 1 else f"{len(cases)} cases need"
            ui.label(f"{count} you to finish a step in the browser.").props('role="alert"')
            for case in cases:
                with ui.element("div").classes("sta-waiting-case"):
                    heading(mask(_case_name(case)), 3)
                    ui.label(f"App: {mask(case.app)}")
                    TextTag("p", mask(case.blocker)).classes("font-semibold")
                    TextTag("p", _HOW_TO)
                    shot = screenshots.get((case.run_id, case.key))
                    if shot is not None:
                        encoded = base64.b64encode(shot).decode("ascii")
                        image = ui.element("img").classes("sta-waiting-shot")
                        image.props["src"] = f"data:image/png;base64,{encoded}"
                        image.props["alt"] = "The page as it was when the case stopped"
                    status = status_line("")
                    with ui.row().classes("items-center gap-3"):
                        ui.button(
                            "Continue",
                            on_click=lambda _, c=case, s=status: self.answer(c, "continue", s),
                        )
                        ui.button(
                            "Fail this case",
                            on_click=lambda _, c=case, s=status: self.answer(c, "fail", s),
                        ).props("outline")

    async def answer(self, case: WaitingCase, answer: Answer, status: ui.label) -> None:
        if self.sources is None:
            return
        files_dir = run_files_dir(self.sources.folders.work, case.run_id)
        sent = await run.io_bound(write_answer, files_dir, case.key, answer)
        if status.is_deleted:
            return
        if not sent:
            status.set_text("This case no longer waits.")
        elif answer == "continue":
            status.set_text("Continuing the case…")
        else:
            status.set_text("Failing the case…")


def render_waiting_notice(project_root: Path) -> None:
    WaitingNotice(project_root).build()
