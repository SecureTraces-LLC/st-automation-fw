"""Build an optional Allure report from the same data and screenshots as run.json."""

from __future__ import annotations

import itertools
import json
import logging
import re
import shutil
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from tempfile import mkdtemp
from uuid import uuid4

from allure_commons.logger import AllureFileLogger
from allure_commons.model2 import (
    ATTACHMENT_PATTERN,
    Attachment,
    Label,
    Parameter,
    Status,
    StatusDetails,
    TestResult,
    TestStepResult,
)

from sta_fw.catalogue import child_environment
from sta_fw.config import Project
from sta_fw.files import write_bytes_atomic
from sta_fw.masking import Masker, project_masker, run_secrets
from sta_fw.processes import ProcessTree
from sta_fw.published_run import (
    ALLURE_REPORT_FILENAME,
    PublishedResult,
    PublishedRunRow,
    PublishedStep,
)
from sta_fw.tools import BUN_MISSING, find_allure_tools

_BUILD_TIMEOUT_SECONDS = 60
_LOG = logging.getLogger(__name__)
_DOCTYPE = re.compile(r"^\s*<!doctype html\s*>", re.IGNORECASE)
_OFFLINE_POLICY = (
    '<meta http-equiv="Content-Security-Policy" content="'
    "default-src 'none'; base-uri 'none'; form-action 'none'; "
    "script-src 'unsafe-inline' data: blob:; style-src 'unsafe-inline' data:; "
    "img-src data: blob:; font-src data:; media-src data: blob:; "
    'worker-src blob:; connect-src data: blob:">'
)
_RESOURCE_ATTRIBUTES = {
    "background",
    "data",
    "manifest",
    "poster",
    "src",
    "xlink:href",
}
_GTM_LOADER = re.compile(
    r"""<script\s+async\s+src=["']https://www\.googletagmanager\.com/gtag/js\?[^"'<>]+["']"""
    r"\s*>\s*</script\s*>",
    re.IGNORECASE,
)
_GTAG_INITIALISER = re.compile(
    r"<script\s*>\s*window\.dataLayer\s*=\s*window\.dataLayer\s*\|\|\s*\[\];"
    r"\s*function\s+gtag\(\)\s*\{\s*dataLayer\.push\(arguments\);\s*\}"
    r"(?:(?!</?script\b).)*</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_ANALYTICS = re.compile(r"googletagmanager|gtag\s*\(", re.IGNORECASE)
_STATUSES = {
    "passed": Status.PASSED,
    "failed": Status.FAILED,
    "error": Status.BROKEN,
    "skipped": Status.SKIPPED,
    "stopped": Status.BROKEN,
    "not run": Status.SKIPPED,
    "running": Status.BROKEN,
}


def _milliseconds(timestamp: str | None) -> int | None:
    return None if timestamp is None else int(datetime.fromisoformat(timestamp).timestamp() * 1000)


def _write_step(
    writer: AllureFileLogger, stage: Path, step: PublishedStep, numbers: Iterator[int]
) -> TestStepResult:
    attachments = []
    for path in step.screenshots:
        # A counter, not a UUID, keeps the path short enough for Windows under a deep work folder.
        filename = ATTACHMENT_PATTERN.format(prefix=next(numbers), ext="png")
        writer.report_attached_file(stage / path, filename)  # type: ignore[no-untyped-call]
        attachments.append(Attachment(name=Path(path).name, source=filename, type="image/png"))
    return TestStepResult(
        name=step.title,
        status=_STATUSES[step.status],
        statusDetails=StatusDetails(message=step.error_message),
        start=_milliseconds(step.started_at),
        stop=_milliseconds(step.finished_at),
        attachments=attachments,
    )


def _write_results(results: Sequence[PublishedResult], stage: Path, result_dir: Path) -> None:
    writer = AllureFileLogger(result_dir)  # type: ignore[no-untyped-call]
    numbers = itertools.count(1)
    for result in results:
        identity = result.case_id
        parameters = []
        if result.variant_id:
            identity = f"{identity}[{result.variant_id}]"
            parameters.append(Parameter(name="variant", value=result.variant_id))
        writer.report_result(  # type: ignore[no-untyped-call]
            TestResult(
                uuid=str(uuid4()),
                historyId=identity,
                testCaseId=result.case_id,
                fullName=identity,
                name=result.case_title,
                status=_STATUSES[result.status],
                statusDetails=StatusDetails(message=result.failure_message),
                start=_milliseconds(result.started_at),
                stop=_milliseconds(result.finished_at),
                labels=[
                    Label(name="parentSuite", value=result.area_title),
                    Label(name="suite", value=result.workflow_title),
                    Label(name="subSuite", value=result.scenario_title),
                    *(Label(name="tag", value=tag) for tag in result.tags),
                    *(Label(name=f"ref:{key}", value=value) for key, value in result.refs),
                ],
                parameters=parameters,
                steps=[_write_step(writer, stage, step, numbers) for step in result.steps],
            )
        )


def _generated_index(output: Path) -> Path | None:
    if output.resolve() != output:
        return None
    for candidate in output.rglob("index.html"):
        if candidate.is_file(follow_symlinks=False) and candidate.resolve().is_relative_to(output):
            return candidate
    return None


class _ReportResources(HTMLParser):
    outside_scripts = False
    outside_resources = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "base" or any(
            name == "http-equiv" and (value or "").strip().lower() == "refresh"
            for name, value in attrs
        ):
            self.outside_resources = True
        for name, value in attrs:
            url = (value or "").strip().lower()
            if not url or url.startswith(("data:", "#")):
                continue
            if tag == "script" and name == "src":
                self.outside_scripts = True
            elif (
                name in _RESOURCE_ATTRIBUTES
                or name == "srcset"
                or (name == "href" and tag in {"link", "image", "use"})
            ):
                self.outside_resources = True


def _offline_report(index: Path) -> tuple[str | None, str | None]:
    html = _GTAG_INITIALISER.sub("", _GTM_LOADER.sub("", index.read_text(encoding="utf-8")))
    sources = _ReportResources()
    sources.feed(html)
    sources.close()
    if sources.outside_scripts or _ANALYTICS.search(html) is not None:
        return None, "the Allure report loads outside scripts"
    if sources.outside_resources:
        return None, "the Allure report loads outside resources"
    # The policy must be parsed before the generated code or any resource reference.
    doctype = _DOCTYPE.match(html)
    at = 0 if doctype is None else doctype.end()
    return html[:at] + _OFFLINE_POLICY + html[at:], None


def _child_environment(root: Path, environ: Mapping[str, str]) -> dict[str, str]:
    home = root / "home"
    temp = root / "temp"
    cache = root / "cache"
    for folder in (home, temp, cache):
        folder.mkdir()
    return child_environment(environ) | {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home),
        "LOCALAPPDATA": str(home),
        "XDG_DATA_HOME": str(home),
        "TMPDIR": str(temp),
        "TEMP": str(temp),
        "TMP": str(temp),
        "XDG_CACHE_HOME": str(cache),
        "BUN_INSTALL_CACHE_DIR": str(cache),
    }


def _report_masker(project: Project, run: PublishedRunRow, environ: Mapping[str, str]) -> Masker:
    if run.environment in project.environments:
        return run_secrets(project, run.environment, environ)[1]
    return project_masker(project, environ)


def build_allure_report(
    project: Project,
    run: PublishedRunRow,
    results: Sequence[PublishedResult],
    stage: Path,
    *,
    environ: Mapping[str, str],
    masker: Masker | None,
) -> str | None:
    """Stage the standalone HTML or return a safe reason it could not be built."""
    root: Path | None = None
    try:
        root = Path(mkdtemp(prefix=".allure-", dir=stage.parent))
        _write_results(results, stage, root / "results")
        tools = find_allure_tools(environ=environ)
        if tools.bun is None:
            return BUN_MISSING
        if tools.cli is None:
            return tools.allure_detail

        if masker is None:
            masker = _report_masker(project, run, environ)
        title = masker.mask(f"Allure run report - {project.settings.name} - {run.run_id}")
        (root / "allurerc.json").write_text(
            json.dumps(
                {
                    "name": title,
                    "plugins": {
                        "awesome": {"options": {"singleFile": True, "reportLanguage": "en"}}
                    },
                }
            ),
            encoding="utf-8",
        )
        with ProcessTree.start(
            [
                str(tools.bun),
                "--bun",
                str(tools.cli),
                "generate",
                "results",
                "--config",
                "allurerc.json",
                "--output",
                "out",
            ],
            cwd=root,
            env=_child_environment(root, environ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as build:
            try:
                returncode = build.wait(timeout=_BUILD_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                build.kill_tree()
                raise
            build.kill_leftovers()
        if returncode != 0:
            return f"Allure report generation failed (exit code {returncode})"
        index = _generated_index(root / "out")
        if index is None or index.stat().st_size == 0:
            return "Allure report generation did not produce index.html"
        html, reason = _offline_report(index)
        if html is None:
            return reason

        target = Path(ALLURE_REPORT_FILENAME)
        ready = root / target.parent
        write_bytes_atomic(ready / target.name, html.encode("utf-8"))
        ready.rename(stage / target.parent)
    except subprocess.TimeoutExpired:
        return "Allure report generation timed out"
    except Exception:
        return "Could not build the Allure report"
    finally:
        if root is not None:
            try:
                shutil.rmtree(root)
            except FileNotFoundError:
                pass
            except OSError:
                _LOG.warning("Allure scratch folder could not be removed for run %s", run.run_id)
    return None
