import os

import pytest

from src.live import fsutil


def _locked(monkeypatch, failures):
    real, calls = os.replace, []

    def fake(src, dst):
        calls.append(1)
        if len(calls) <= failures:
            raise PermissionError("locked")
        real(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", fake)
    monkeypatch.setattr(fsutil.time, "sleep", lambda _: None)
    return calls


def test_retries_until_lock_clears(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.json"
    src.write_text("new")
    calls = _locked(monkeypatch, 3)
    fsutil.replace_with_retry(src, dst)
    assert dst.read_text() == "new" and len(calls) == 4


def test_gives_up_on_permanent_lock(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.json"
    src.write_text("new")
    calls = _locked(monkeypatch, 99)
    with pytest.raises(PermissionError):
        fsutil.replace_with_retry(src, dst)
    assert len(calls) == 10
