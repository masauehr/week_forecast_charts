# coding: utf-8
"""定期実行の通信を止める時間帯（通勤で Mac のネットワークが切れる 17時〜19時過ぎ）。

launchd から直接起動されたとき（親プロセスが launchd = PID 1）だけ止める。
手動実行・画面の「同期」ボタンは時間帯に関係なく動く。GitHub Actions（クラウド側）には関係しない。
"""
import os
from datetime import datetime, time

# Mac の地方時（JST）。GSM の作成は約8分かかるので、17時より少し前から止める
QUIET_START = time(16, 50)
QUIET_END = time(19, 30)
LAUNCHD_PID = 1


def skip_now(now=None, ppid=None):
    """launchd の定期実行で、かつ停止時間帯なら True。"""
    ppid = os.getppid() if ppid is None else ppid
    now = now or datetime.now()
    return ppid == LAUNCHD_PID and QUIET_START <= now.time() < QUIET_END
