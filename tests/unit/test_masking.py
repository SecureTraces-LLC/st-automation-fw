from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest
from _pytest._io.saferepr import saferepr

from sta_fw.config import EnvironmentConfig, Project, ProjectSettings
from sta_fw.masking import (
    MASK,
    MAX_STORED_CHARS,
    Masker,
    project_masker,
    run_secrets,
    short_secrets_problem,
)


def test_masks_every_known_value_of_four_or_more_characters() -> None:
    masker = Masker(["s3cret-token", "abc"])

    assert masker.mask("token=s3cret-token; pin=abc") == f"token={MASK}; pin=abc"


def test_longer_secret_containing_a_shorter_one_leaves_no_part_visible() -> None:
    masker = Masker(["abcd", "abcd1234"])

    masked = masker.mask("value abcd1234 and abcd")

    assert "1234" not in masked
    assert "abcd" not in masked


def test_secret_straddling_the_cut_is_masked_before_cutting() -> None:
    secret = "TOPSECRETVALUE"
    text = "x" * (MAX_STORED_CHARS - 5) + secret + "y" * 10

    masked = Masker([secret]).mask(text)

    assert len(masked) == MAX_STORED_CHARS
    for size in range(4, len(secret) + 1):
        assert secret[:size] not in masked


def test_error_text_keeps_its_last_characters() -> None:
    text = "start " + "x" * 5000 + " File test_orders.py, line 42"

    masked = Masker([]).mask_error(text)

    assert len(masked) == MAX_STORED_CHARS
    assert masked.endswith("line 42")


def test_other_text_keeps_its_first_characters() -> None:
    masked = Masker([]).mask("title " + "x" * 5000)

    assert masked.startswith("title ")
    assert len(masked) == MAX_STORED_CHARS


def test_paths_inside_the_project_become_relative(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    text = (
        f'File "{root}/workflows/sales/orders/test_one.py", line 3; also {root.as_posix()}/apps/x'
    )

    masked = Masker([], root).mask_error(text)

    assert str(root) not in masked
    assert 'File "workflows/sales/orders/test_one.py", line 3' in masked
    assert "also apps/x" in masked


def test_empty_secret_list_and_short_text_are_unchanged() -> None:
    assert Masker([]).mask("plain") == "plain"


@pytest.mark.parametrize(
    ("secret", "printed"),
    [
        ("pa\\ss1234", "pa\\\\ss1234"),
        ('it\'s "key"', 'it\\\'s "key"'),
        ("tab\there1", "tab\\there1"),
    ],
    ids=["backslash", "both-quotes-repr", "control-character"],
)
def test_secret_shown_through_repr_is_masked(secret: str, printed: str) -> None:
    text = f"KeyError: {secret!r} and {printed}"
    masked = Masker([secret]).mask(text)
    assert printed not in masked
    assert secret not in masked


def test_secret_inside_the_project_path_does_not_keep_the_path(tmp_path: Path) -> None:
    root = tmp_path / "token-abcd1234" / "proj"
    root.mkdir(parents=True)
    masked = Masker(["token-abcd1234"], root).mask(f"{root.as_posix()}/apps/shop/actions.py")
    assert masked == "apps/shop/actions.py"


def test_contains_secret() -> None:
    masker = Masker(["abcd1234", "xy"])
    assert masker.contains_secret("card-abcd1234")
    assert not masker.contains_secret("card-xy")


def test_secret_with_one_quote_inside_a_longer_repr_is_masked() -> None:
    text = repr("pre can't1 \" post")
    assert "can\\'t1" in text
    assert "can\\'t1" not in Masker(["can't1"]).mask(text)


@pytest.mark.parametrize(
    "printed",
    [
        "c:\\users\\owner\\project\\apps\\shop.py",
        "C:\\\\Users\\\\Owner\\\\Project\\\\apps\\\\shop.py",
        "C:/Users/Owner/Project/apps/shop.py",
    ],
    ids=["other-case", "repr-escaped", "forward-slashes"],
)
def test_windows_project_path_is_removed_in_any_printed_form(printed: str) -> None:
    masker = Masker([], Path("C:\\Users\\Owner\\Project"), platform="win32")
    assert masker.mask(f"at {printed}:3").replace("\\\\", "\\") in {
        "at apps\\shop.py:3",
        "at apps/shop.py:3",
    }


def test_linux_project_path_keeps_case() -> None:
    masker = Masker([], Path("/srv/Project"), platform="linux")
    assert masker.mask("/srv/project/a.py and /srv/Project/b.py") == "/srv/project/a.py and b.py"


def test_run_secrets_reads_only_the_environments_declared_names(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("QA_TOKEN=from-dotenv-qa\n", encoding="utf-8")
    project = Project(
        root=tmp_path,
        settings=ProjectSettings(name="Demo"),
        environments={
            "qa": EnvironmentConfig.model_validate(
                {"apps": {"shop": {"secrets": ["QA_TOKEN", "QA_KEY"]}}}
            ),
            "prod": EnvironmentConfig.model_validate(
                {"apps": {"shop": {"secrets": ["PROD_TOKEN"]}}}
            ),
        },
        apps=("shop",),
    )
    environ = {"QA_KEY": "qa-key-value", "PROD_TOKEN": "prod-token-value"}

    values, masker = run_secrets(project, "qa", environ)

    assert values == {"QA_TOKEN": "from-dotenv-qa", "QA_KEY": "qa-key-value"}
    text = f"a from-dotenv-qa b qa-key-value c prod-token-value {tmp_path}/x.py"
    assert masker.mask(text) == f"a {MASK} b {MASK} c prod-token-value x.py"


def test_project_masker_masks_every_environments_secrets(tmp_path: Path) -> None:
    project = Project(
        root=tmp_path,
        settings=ProjectSettings(name="Demo"),
        environments={
            "qa": EnvironmentConfig.model_validate({"apps": {"shop": {"secrets": ["QA_TOKEN"]}}}),
            "prod": EnvironmentConfig.model_validate(
                {"apps": {"shop": {"secrets": ["PROD_TOKEN"]}}}
            ),
        },
        apps=("shop",),
    )
    environ = {"QA_TOKEN": "qa-token-value", "PROD_TOKEN": "prod-token-value", "OTHER": "other-v"}

    masker = project_masker(project, environ)

    text = f"qa-token-value prod-token-value other-v {tmp_path}/x.py"
    assert masker.mask(text) == f"{MASK} {MASK} other-v x.py"


def test_mask_whole_masks_without_cutting(tmp_path: Path) -> None:
    secret = "TOPSECRETVALUE"
    text = f"{tmp_path}/a.py " + "x" * (MAX_STORED_CHARS * 3) + f" {secret} end"

    masked = Masker([secret], tmp_path).mask_whole(text)

    assert masked == "a.py " + "x" * (MAX_STORED_CHARS * 3) + f" {MASK} end"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("rootdir: /srv/project", "rootdir: ."),
        ("rootdir: /srv/project\nconfigfile: pytest.ini", "rootdir: .\nconfigfile: pytest.ini"),
        ("cwd '/srv/project' and \"/srv/project\"", "cwd '.' and \".\""),
        ("(/srv/project), /srv/project: done", "(.), .: done"),
        ("/srv/project/apps/x.py", "apps/x.py"),
    ],
    ids=["end-of-text", "end-of-line", "quoted", "punctuation", "longer-path"],
)
def test_project_root_ending_a_token_becomes_a_dot(text: str, expected: str) -> None:
    masker = Masker([], Path("/srv/project"), platform="linux")
    assert masker.mask(text) == expected


@pytest.mark.parametrize(
    "text",
    ["/srv/project-old", "/srv/project-old/a.py", "/srv/projects", "/srv/project.bak"],
    ids=["sibling", "sibling-path", "longer-name", "suffix"],
)
def test_sibling_folder_starting_with_the_root_name_is_untouched(text: str) -> None:
    masker = Masker([], Path("/srv/project"), platform="linux")
    assert masker.mask(text) == text


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("rootdir: c:\\users\\owner\\project", "rootdir: ."),
        ("cwd='C:\\\\Users\\\\Owner\\\\Project'", "cwd='.'"),
        ("in C:/Users/Owner/Project, then", "in ., then"),
        ("C:\\Users\\Owner\\Project-old", "C:\\Users\\Owner\\Project-old"),
    ],
    ids=["other-case", "repr-escaped", "forward-slashes", "sibling"],
)
def test_windows_project_root_ending_a_token_becomes_a_dot(printed: str, expected: str) -> None:
    masker = Masker([], Path("C:\\Users\\Owner\\Project"), platform="win32")
    assert masker.mask(printed) == expected


_CHANGED_SECRET = 'Pa55/w+rd=Q9 é&"x'


@pytest.mark.parametrize(
    "printed",
    [
        quote(_CHANGED_SECRET, safe=""),
        quote(_CHANGED_SECRET),
        quote_plus(_CHANGED_SECRET),
        json.dumps(_CHANGED_SECRET)[1:-1],
        json.dumps(_CHANGED_SECRET, ensure_ascii=False)[1:-1],
        base64.b64encode(_CHANGED_SECRET.encode()).decode(),
        base64.urlsafe_b64encode(_CHANGED_SECRET.encode()).decode().rstrip("="),
    ],
    ids=["url-encoded", "url-path", "form-encoded", "json-ascii", "json", "base64", "base64-url"],
)
def test_common_changed_forms_of_a_secret_are_masked(printed: str) -> None:
    assert printed != _CHANGED_SECRET
    masked = Masker([_CHANGED_SECRET]).mask(f"GET /login?pw={printed}&next=1 failed")

    assert printed not in masked
    assert MASK in masked
    assert masked.endswith("&next=1 failed")


@pytest.mark.parametrize("user", ["u", "ab", "tom", "tomsmith", "x" * 11])
def test_a_secret_inside_a_basic_auth_header_is_masked_whatever_the_user_name(user: str) -> None:
    password = "SuperSecretPassword!"
    header = base64.b64encode(f"{user}:{password}".encode()).decode()

    masked = Masker([password]).mask(f"Authorization: Basic {header}")

    assert MASK in masked
    # Only the characters that also carry the user name's bits, and the last one, may stay.
    user_chars = -(-(len(user) + 1) // 3) * 4
    assert len(masked.removeprefix("Authorization: Basic ").replace(MASK, "")) <= user_chars + 4


def test_a_secret_cut_by_pytests_shortened_repr_leaves_no_fragment() -> None:
    secret = "TopSecretValue42"
    # saferepr keeps 118 characters, the quote included, before its "...".
    shown = saferepr("x" * 110 + secret + "y" * 300, maxsize=240)
    assert "..." in shown
    assert secret not in shown
    left, _, right = shown.partition("...")
    assert any(secret[:n] in left or secret[-n:] in right for n in range(3, len(secret)))

    masked = Masker([secret]).mask_error(f"AssertionError: assert {shown} == 'x'")

    for n in range(3, len(secret)):
        assert secret[:n] + "..." not in masked
        assert "..." + secret[-n:] not in masked


@pytest.mark.parametrize(
    "text",
    [
        "Loading... done",
        "To... and ...42 only",
        "x...Secret is fine",
    ],
    ids=["prose", "two-characters", "middle-of-the-secret"],
)
def test_text_beside_an_ellipsis_is_left_alone_unless_it_starts_or_ends_the_secret(
    text: str,
) -> None:
    assert Masker(["TopSecretValue42"]).mask(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("start TopSec...", f"start {MASK}..."),
        ("...tValue42 end", f"...{MASK} end"),
        ("aTop...e42b", f"a{MASK}...{MASK}b"),
    ],
    ids=["start-before", "end-after", "both-sides"],
)
def test_the_start_or_end_of_a_secret_beside_an_ellipsis_is_masked(
    text: str, expected: str
) -> None:
    assert Masker(["TopSecretValue42"]).mask(text) == expected


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, None),
        ({"SHOP_TOKEN": "abcd"}, None),
        (
            {"SHOP_PIN": "q7z", "SHOP_TOKEN": "abcd", "SHOP_CODE": "1"},
            "Secrets of qa shorter than 4 characters: SHOP_PIN, SHOP_CODE; masking so short a "
            "value would change ordinary text, so it cannot be kept out of stored and published "
            "text. Use a value of at least 4 characters.",
        ),
    ],
    ids=["none", "long-enough", "too-short"],
)
def test_short_secret_values_are_refused_by_name(
    values: dict[str, str], expected: str | None
) -> None:
    problem = short_secrets_problem("qa", values)

    assert problem == expected
    assert problem is None or "q7z" not in problem


def test_a_secret_with_an_undecodable_byte_is_masked_also_url_encoded() -> None:
    # os.environ on Linux and macOS keeps a byte that is not UTF-8 as a lone surrogate.
    secret = b"abc\xffdef".decode("utf-8", "surrogateescape")

    masked = Masker([secret]).mask(f"value {secret} in /login?pw=abc%FFdef")

    assert masked == f"value {MASK} in /login?pw={MASK}"


def test_a_secret_with_a_lone_surrogate_still_builds_a_masker() -> None:
    assert Masker(["abc\ud800def"]).mask("value abc\ud800def") == f"value {MASK}"


_UV_PYTHON_ERROR = (
    "E   {home}{sep}.local{sep}share{sep}uv{sep}python{sep}cpython-3.15.3{sep}lib{sep}"
    "importlib{sep}__init__.py:88: in import_module"
)


@pytest.mark.parametrize(
    ("platform", "home", "printed", "expected"),
    [
        (
            "linux",
            "/home/alice",
            _UV_PYTHON_ERROR.format(home="/home/alice", sep="/"),
            _UV_PYTHON_ERROR.format(home="~", sep="/"),
        ),
        (
            "win32",
            "C:\\Users\\Alice",
            _UV_PYTHON_ERROR.format(home="c:\\users\\alice", sep="\\"),
            _UV_PYTHON_ERROR.format(home="~", sep="\\"),
        ),
        (
            "win32",
            "C:\\Users\\Alice",
            _UV_PYTHON_ERROR.format(home="C:\\\\Users\\\\Alice", sep="\\\\"),
            _UV_PYTHON_ERROR.format(home="~", sep="\\\\"),
        ),
        ("linux", "/home/alice", "cd /home/alice && ls", "cd ~ && ls"),
        ("linux", "/home/alice", "/home/alice2/notes.txt", "/home/alice2/notes.txt"),
        ("linux", "/home/alice", "/srv/other/notes.txt", "/srv/other/notes.txt"),
    ],
    ids=["posix", "windows", "windows-repr", "home-itself", "sibling", "outside-home"],
)
def test_paths_in_the_home_folder_start_with_a_tilde(
    platform: str, home: str, printed: str, expected: str
) -> None:
    masker = Masker([], Path("/srv/project"), platform, home=Path(home))

    assert masker.mask_error(printed) == expected


@pytest.mark.parametrize(
    ("platform", "root", "home", "text", "expected"),
    [
        (
            "linux",
            "/home/alice/project",
            "/home/alice",
            "/home/alice/project/apps/x.py and /home/alice/other/y.py",
            "apps/x.py and ~/other/y.py",
        ),
        (
            "win32",
            "C:\\Users\\Alice\\project",
            "C:\\Users\\Alice",
            "C:\\Users\\Alice\\project\\apps\\x.py and C:\\Users\\Alice\\other\\y.py",
            "apps\\x.py and ~\\other\\y.py",
        ),
    ],
    ids=["posix", "windows"],
)
def test_the_project_inside_the_home_folder_stays_relative(
    platform: str, root: str, home: str, text: str, expected: str
) -> None:
    assert Masker([], Path(root), platform, home=Path(home)).mask(text) == expected


def test_the_home_folder_is_the_users_own_by_default() -> None:
    home = Path.home()

    assert Masker([]).mask(f"at {home / 'notes.txt'}") == f"at ~{os.sep}notes.txt"
