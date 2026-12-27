# coding: utf-8
"""fetch_ens の単体テスト（ネットワーク不要）。"""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetch_ens as fe


def _row(param, levtype, level, number, off, ln, typ="pf"):
    d = {"type": typ, "param": param, "levtype": levtype, "number": str(number),
         "_offset": off, "_length": ln}
    if level is not None:
        d["levelist"] = level
    return d


def test_parse_init():
    t = fe.parse_init("2026111312")
    assert t == datetime(2026, 11, 13, 12, tzinfo=timezone.utc)


def test_base_url():
    t = fe.parse_init("2026111312")
    assert fe.base_url(t, 120) == ("https://storage.googleapis.com/ecmwf-open-data/20261113/12z/ifs/0p25/enfo/"
                                   "20261113120000-120h-enfo-ef")


def test_select_rows_picks_only_target_and_sorts():
    rows = [
        _row("gh", "pl", "500", 2, 300, 10),
        _row("t", "pl", "850", 1, 100, 10),
        _row("gh", "pl", "850", 1, 50, 10),      # 別の面 → 除外
        _row("msl", "sfc", None, 1, 200, 10),
        _row("gh", "pl", "500", 1, 0, 10, typ="cf"),   # コントロールは除外
    ]
    got = fe.select_rows(rows, ("z500", "t850", "msl"))
    assert [(n, x["_offset"]) for n, x in got] == [("t850", 100), ("msl", 200), ("z500", 300)]


def test_merge_ranges():
    assert fe.merge_ranges([(0, 10), (10, 5), (20, 5)]) == [(0, 15), (20, 5)]
    assert fe.merge_ranges([(30, 5), (0, 10)]) == [(0, 10), (30, 5)]


def test_candidate_inits_only_00_12():
    assert all(t.hour in (0, 12) for t in fe.candidate_inits(2))


def test_step_path_is_per_variable():
    t = fe.parse_init("2026111312")
    a = fe.step_path(t, 24, "z500", Path("/x"))
    b = fe.step_path(t, 24, "t850", Path("/x"))
    assert a != b and a.name == "f024_z500.grib2" and b.name == "f024_t850.grib2"


class _Res:
    def __init__(self, status, text="", content=b""):
        self.status_code, self.text, self.content = status, text, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise fe.requests.HTTPError(f"HTTP {self.status_code}", response=self)


def _fake_get(monkeypatch, responses):
    """responses を順に返す requests.get に差し替え、待ち時間の記録を返す。"""
    it, waits = iter(responses), []
    monkeypatch.setattr(fe.requests, "get", lambda *a, **k: next(it))
    monkeypatch.setattr(fe.time, "sleep", waits.append)
    return waits


def test_read_index_tries_next_source_without_waiting(monkeypatch):
    waits = _fake_get(monkeypatch, [_Res(404), _Res(503), _Res(200, '{"a": 1}\n')])
    assert fe.read_index(fe.parse_init("2026111312"), 0) == [{"a": 1}]
    assert waits == []


def test_read_index_retries_when_all_sources_fail(monkeypatch):
    n = len(fe.ECM_BASES)
    waits = _fake_get(monkeypatch, [_Res(401)] * n + [_Res(200, '{"a": 1}\n')])
    assert fe.read_index(fe.parse_init("2026111312"), 0) == [{"a": 1}]
    assert waits == list(fe.RETRY_WAITS[:1])


def test_read_index_does_not_retry_404(monkeypatch):
    waits = _fake_get(monkeypatch, [_Res(404), _Res(503), _Res(404)])
    with pytest.raises(fe.requests.HTTPError):
        fe.read_index(fe.parse_init("2026111312"), 0)
    assert waits == []


def test_get_range_retries_then_gives_up(monkeypatch):
    waits = _fake_get(monkeypatch, [_Res(401)] * (len(fe.RETRY_WAITS) + 1))
    with pytest.raises(fe.requests.RequestException):
        fe._get_range(["u"], 0, 3)
    assert waits == list(fe.RETRY_WAITS)
