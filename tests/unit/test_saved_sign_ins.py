from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path

import pytest

from sta_fw import saved_sign_ins
from sta_fw.saved_sign_ins import SIGN_INS_DIRNAME, SavedSignIns

_STATE = b'{"cookies": [], "origins": []}'
_URL = "https://qa.shop.example.test"


def _file_name(app: str, address: str = _URL) -> str:
    digest = hashlib.sha256(address.encode("utf-8")).hexdigest()[:12]
    return f"{app}-{digest}.json"


def test_a_saved_sign_in_is_read_back_unchanged(tmp_path: Path) -> None:
    store = SavedSignIns(tmp_path, "qa")

    assert store.save("shop", _URL, _STATE) is True

    assert store.read("shop", _URL) == _STATE
    assert (tmp_path / SIGN_INS_DIRNAME / "qa" / _file_name("shop")).read_bytes() == _STATE


def test_saving_again_replaces_the_earlier_sign_in(tmp_path: Path) -> None:
    store = SavedSignIns(tmp_path, "qa")
    store.save("shop", _URL, b"old")

    store.save("shop", _URL, b"new")

    assert store.read("shop", _URL) == b"new"


def test_sign_ins_are_kept_apart_per_environment_and_app(tmp_path: Path) -> None:
    SavedSignIns(tmp_path, "qa").save("shop", _URL, b"qa-shop")
    SavedSignIns(tmp_path, "prod").save("shop", _URL, b"prod-shop")
    SavedSignIns(tmp_path, "qa").save("wms", _URL, b"qa-wms")

    assert SavedSignIns(tmp_path, "qa").read("shop", _URL) == b"qa-shop"
    assert SavedSignIns(tmp_path, "prod").read("shop", _URL) == b"prod-shop"
    assert SavedSignIns(tmp_path, "qa").read("wms", _URL) == b"qa-wms"
    assert SavedSignIns(tmp_path, "prod").read("wms", _URL) is None


def test_reading_a_missing_sign_in_gives_none(tmp_path: Path) -> None:
    assert SavedSignIns(tmp_path, "qa").read("shop", _URL) is None


def test_a_linked_sign_in_file_is_not_read(tmp_path: Path) -> None:
    store = SavedSignIns(tmp_path, "qa")
    store.save("real", _URL, _STATE)
    folder = tmp_path / SIGN_INS_DIRNAME / "qa"
    try:
        (folder / _file_name("shop")).symlink_to(folder / "real.json")
    except OSError, NotImplementedError:
        pytest.skip("symbolic links are not available")

    assert store.read("shop", _URL) is None


def test_a_sign_in_file_larger_than_the_limit_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SavedSignIns(tmp_path, "qa")
    store.save("shop", _URL, b"x" * 11)
    monkeypatch.setattr(saved_sign_ins, "MAX_SAVED_SIGN_IN_BYTES", 10)

    assert store.read("shop", _URL) is None


def test_a_sign_in_file_at_the_limit_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SavedSignIns(tmp_path, "qa")
    store.save("shop", _URL, b"x" * 10)
    monkeypatch.setattr(saved_sign_ins, "MAX_SAVED_SIGN_IN_BYTES", 10)

    assert store.read("shop", _URL) == b"x" * 10


def test_forgetting_removes_only_that_sign_in(tmp_path: Path) -> None:
    store = SavedSignIns(tmp_path, "qa")
    store.save("shop", _URL, _STATE)
    store.save("wms", _URL, _STATE)

    store.forget("shop", _URL)

    assert store.read("shop", _URL) is None
    assert store.read("wms", _URL) == _STATE


def test_forgetting_only_what_was_read_keeps_a_sign_in_saved_since(tmp_path: Path) -> None:
    store = SavedSignIns(tmp_path, "qa")
    store.save("shop", _URL, b"old")
    store.save("shop", _URL, b"newer")

    store.forget("shop", _URL, only=b"old")
    assert store.read("shop", _URL) == b"newer"

    store.forget("shop", _URL, only=b"newer")
    assert store.read("shop", _URL) is None


def test_forgetting_a_missing_sign_in_is_quiet(tmp_path: Path) -> None:
    SavedSignIns(tmp_path, "qa").forget("shop", _URL)


def test_saving_reports_false_when_the_work_folder_cannot_hold_it(tmp_path: Path) -> None:
    blocked = tmp_path / "work"
    blocked.write_text("a file, not a folder", encoding="utf-8")

    assert SavedSignIns(blocked, "qa").save("shop", _URL, _STATE) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_saved_sign_in_is_readable_by_this_user_only(tmp_path: Path) -> None:
    SavedSignIns(tmp_path, "qa").save("shop", _URL, _STATE)

    mode = stat.S_IMODE(os.stat(tmp_path / SIGN_INS_DIRNAME / "qa" / _file_name("shop")).st_mode)

    assert mode == 0o600


def test_a_sign_in_saved_for_one_address_is_not_offered_for_another(tmp_path: Path) -> None:
    store = SavedSignIns(tmp_path, "qa")
    store.save("shop", _URL, _STATE)

    assert store.read("shop", "https://staging.shop.example.test") is None
    assert store.read("shop", _URL) == _STATE


def test_saving_through_a_linked_environment_folder_is_refused(tmp_path: Path) -> None:
    other = SavedSignIns(tmp_path, "prod")
    other.save("shop", _URL, b"prod-shop")
    (tmp_path / SIGN_INS_DIRNAME / "qa").parent.mkdir(parents=True, exist_ok=True)
    try:
        (tmp_path / SIGN_INS_DIRNAME / "qa").symlink_to(
            tmp_path / SIGN_INS_DIRNAME / "prod", target_is_directory=True
        )
    except OSError, NotImplementedError:
        pytest.skip("symbolic links are not available")

    assert SavedSignIns(tmp_path, "qa").save("shop", _URL, b"qa-shop") is False

    assert other.read("shop", _URL) == b"prod-shop"
    assert [p.name for p in (tmp_path / SIGN_INS_DIRNAME / "prod").iterdir()] == [
        _file_name("shop")
    ]
