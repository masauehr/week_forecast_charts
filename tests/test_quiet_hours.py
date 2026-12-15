from datetime import datetime

import quiet_hours as q


def at(h, m):
    return datetime(2026, 12, 15, h, m)


def test_launchd_は停止時間帯だけ止まる():
    assert not q.skip_now(at(16, 49), 1)
    assert q.skip_now(at(16, 50), 1)
    assert q.skip_now(at(19, 29), 1)
    assert not q.skip_now(at(19, 30), 1)


def test_手動実行は止めない():
    assert not q.skip_now(at(18, 0), 12345)
