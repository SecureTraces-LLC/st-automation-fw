from __future__ import annotations

import time
from pathlib import Path

import pytest

from tests.sign_in_server import SIGN_IN_ACTIONS, SignInSite, run_sign_in_site

pytestmark = [pytest.mark.integration, pytest.mark.browser]


def _write_file(root: Path, rel_path: str, content: str) -> None:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _make_project(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    site: SignInSite,
    *,
    within_seconds: int = 5,
) -> tuple[Path, Path]:
    work = tmp_path / "work"
    output = tmp_path / "output"
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(output))
    pytester.makeini("[pytest]\naddopts = -p no:faker\n")
    _write_file(pytester.path, "automation.yaml", "name: Sign In Demo\ndefault_environment: qa\n")
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        f"production: false\napps:\n  shop:\n    ui_url: {site.base_url}\n    timeout_ms: 5000\n",
    )
    _write_file(pytester.path, "apps/shop/__init__.py", "")
    _write_file(
        pytester.path, "apps/shop/actions.py", SIGN_IN_ACTIONS.format(within=within_seconds)
    )
    _write_file(
        pytester.path,
        "workflows/shop/home/test_home.py",
        "import pytest\n\n\n"
        '@pytest.mark.case_id("SIGN-1")\n'
        "def test_signed_in_home(shop):\n"
        "    shop.sign_in()\n"
        '    shop.expect(shop.page.get_by_role("heading", name="Home")).to_be_visible()\n',
    )
    return work, output


@pytest.mark.parametrize(
    ("second_step", "blocker"),
    [
        ("code", "A one-time code is needed"),
        ("passkey", "A passkey or security key is needed"),
    ],
)
def test_hidden_run_fails_at_once_when_the_sign_in_needs_a_person(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    second_step: str,
    blocker: str,
) -> None:
    with run_sign_in_site(second_step) as site:  # type: ignore[arg-type]
        work, _output = _make_project(pytester, tmp_path, monkeypatch, site, within_seconds=120)
        started = time.monotonic()
        result = pytester.runpytest_subprocess()
        elapsed = time.monotonic() - started

    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines([f"*Needs a person: {blocker}*"])
    # Well inside the 120 s the sign-in was given: the blocker was named, not waited out.
    assert elapsed < 60
    assert not (work / "sign-ins").exists()


def test_hidden_run_fails_when_the_sign_in_never_finishes(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_sign_in_site() as site:
        _make_project(pytester, tmp_path, monkeypatch, site, within_seconds=2)
        _write_file(
            pytester.path,
            "apps/shop/actions.py",
            SIGN_IN_ACTIONS.format(within=2).replace('name="Sign out"', 'name="Never shown"'),
        )
        result = pytester.runpytest_subprocess()

    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Needs a person: Signing in to shop did not finish within 2s*"])


def test_sign_in_is_saved_reused_and_replaced_once_it_stops_working(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with run_sign_in_site() as site:
        work, output = _make_project(pytester, tmp_path, monkeypatch, site)
        pytester.runpytest_subprocess().assert_outcomes(passed=1)
        assert site.form_posts == 1
        [saved] = (work / "sign-ins" / "qa").glob("shop-*.json")
        assert site.token in saved.read_text(encoding="utf-8")

        pytester.runpytest_subprocess().assert_outcomes(passed=1)
        assert site.form_posts == 1

        site.expire_sign_ins()
        pytester.runpytest_subprocess().assert_outcomes(passed=1)
        assert site.form_posts == 2
        assert site.token in saved.read_text(encoding="utf-8")

    assert not any(path.name == "sign-ins" for path in output.rglob("*"))
