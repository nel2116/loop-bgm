"""テスト全体の設定。"""

import os

# 長尺版（既定は10分）を 6 秒にして、長尺版を作る用途の曲をレンダーするテストを軽くする。子プロセスにも効く。
# 実尺は Tests/test_export.py の slow のテストが export.LONG_SECONDS を戻して確かめる。
os.environ.setdefault("LOOPBGM_LONG_SECONDS", "6")
