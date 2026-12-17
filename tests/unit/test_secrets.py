from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from sta_fw.config import ConfigError
from sta_fw.secrets import (
    MissingSecretError,
    Secret,
    UndeclaredSecretError,
    declare_run_secrets,
    end_run_secrets,
    missing_secrets,
    secret,
    secret_values,
)


def test_reads_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_TEST_TOKEN", "value-1")

    assert secret("AF_TEST_TOKEN").reveal() == "value-1"


@pytest.mark.parametrize("value", [None, ""])
def test_missing_or_empty_variable_names_the_variable_only(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("AF_TEST_TOKEN", raising=False)
    else:
        monkeypatch.setenv("AF_TEST_TOKEN", value)

    with pytest.raises(MissingSecretError, match="AF_TEST_TOKEN is not set"):
        secret("AF_TEST_TOKEN")


@pytest.fixture
def qa_run() -> Iterator[None]:
    declare_run_secrets(["AF_TEST_TOKEN"], "environments/qa.yaml")
    try:
        yield
    finally:
        end_run_secrets()


@pytest.mark.usefixtures("qa_run")
def test_a_run_reads_a_name_its_environment_declares(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_TEST_TOKEN", "value-5")

    assert secret("AF_TEST_TOKEN").reveal() == "value-5"


@pytest.mark.usefixtures("qa_run")
@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("AF_OTHER_TOKEN", "AF_OTHER_TOKEN is not declared under secrets: in environments/qa.yaml"),
        (
            "undeclared-value-6",
            "The requested secret is not declared under secrets: in environments/qa.yaml",
        ),
    ],
    ids=["variable-name", "not-a-variable-name"],
)
def test_a_run_refuses_a_name_its_environment_does_not_declare(
    monkeypatch: pytest.MonkeyPatch, name: str, message: str
) -> None:
    # Only declared names are masked, so an undeclared value would be stored and published.
    monkeypatch.setenv("AF_OTHER_TOKEN", "undeclared-value-6")

    with pytest.raises(UndeclaredSecretError) as info:
        secret(name)

    assert str(info.value) == message


def test_outside_a_run_any_name_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_run_secrets(["AF_TEST_TOKEN"], "environments/qa.yaml")
    end_run_secrets()
    monkeypatch.setenv("AF_OTHER_TOKEN", "value-7")

    assert secret("AF_OTHER_TOKEN").reveal() == "value-7"


def test_equal_only_with_the_same_name_and_value() -> None:
    a = Secret("AF_TEST_TOKEN", "value-3")

    assert a == Secret("AF_TEST_TOKEN", "value-3")
    assert a != Secret("AF_TEST_TOKEN", "value-4")
    assert a != Secret("AF_OTHER_TOKEN", "value-3")
    assert a != "value-3"
    assert len({a, Secret("AF_TEST_TOKEN", "value-3"), Secret("AF_OTHER_TOKEN", "value-3")}) == 2


def test_never_prints_its_value() -> None:
    s = Secret("AF_TEST_TOKEN", "value-2")

    for text in (repr(s), str(s), f"{s}", f"{[s]}"):
        assert "value-2" not in text
        assert "AF_TEST_TOKEN" in text


def test_secret_values_prefers_env_over_dotenv_and_ignores_undeclared(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "SHOP_USER=dotenv-user\n"
        "SHOP_PASS=dotenv-pass\n"
        "EMPTY_BOTH=\n"
        "UNDECLARED_PROD_KEY=prod-only-value\n",
        encoding="utf-8",
    )
    before = dict(os.environ)

    values = secret_values(
        ["SHOP_USER", "SHOP_PASS", "EMPTY_BOTH", "MISSING_KEY"],
        tmp_path,
        environ={"SHOP_USER": "env-user", "SHOP_PASS": "", "EMPTY_BOTH": ""},
    )

    assert values == {
        "SHOP_USER": "env-user",
        "SHOP_PASS": "dotenv-pass",
    }
    assert "UNDECLARED_PROD_KEY" not in values
    assert dict(os.environ) == before


def test_secret_values_handles_missing_dotenv_file(tmp_path: Path) -> None:
    values = secret_values(["SHOP_USER", "SHOP_PASS"], tmp_path, environ={"SHOP_USER": "u"})

    assert values == {"SHOP_USER": "u"}


def test_missing_secrets_preserves_order(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECOND=from-dotenv\nFOURTH=\n", encoding="utf-8")

    missing = missing_secrets(
        ["FIRST", "SECOND", "THIRD", "FOURTH", "FIFTH"],
        tmp_path,
        environ={"THIRD": "from-env"},
    )

    assert missing == ["FIRST", "FOURTH", "FIFTH"]


def test_dotenv_values_are_read_literally(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "QA_TOKEN=${PROD_TOKEN}\nPROD_TOKEN=prod-value\nQA_PASSWORD=pa$${word}\n", encoding="utf-8"
    )

    values = secret_values(["QA_TOKEN", "QA_PASSWORD"], tmp_path, environ={})

    assert values == {"QA_TOKEN": "${PROD_TOKEN}", "QA_PASSWORD": "pa$${word}"}


def test_dotenv_that_is_not_utf8_is_a_config_error(tmp_path: Path) -> None:
    (tmp_path / ".env").write_bytes("SHOP_USER=secret-value\n".encode("utf-16"))

    with pytest.raises(ConfigError) as exc_info:
        secret_values(["SHOP_USER"], tmp_path, environ={})

    assert str(exc_info.value) == ".env: not UTF-8 text (save it as UTF-8)"
