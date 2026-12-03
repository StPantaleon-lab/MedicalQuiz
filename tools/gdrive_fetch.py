"""Google Drive の共有リンク（フォルダ／ファイル）から講義資料を取ってくる。

gdown のフォルダ取得は、一度辿ったフォルダを覚えていないため、
フォルダ同士が互いのショートカットを持っていると（例: 前期 ⇄ 後期）一覧取得が終わらなくなる。
ここでは gdown の内部関数を包んで「同じフォルダは1回だけ」「深さ8まで」にしてから取得する。

使い方: python tools/gdrive_fetch.py URL 保存先フォルダ
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

MAX_DEPTH = 8
MAX_FOLDERS = 300
TIME_LIMIT = 20 * 60  # 一覧取得にかける最大秒数


def main() -> int:
    url, out = sys.argv[1], Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    try:
        import importlib
        import gdown
        gf = importlib.import_module("gdown.download_folder")  # 同名の関数があるので sys.modules から取る
    except ImportError:
        print("gdown がありません（.venv/bin/pip install gdown）", file=sys.stderr)
        return 1

    if "/folders/" not in url:
        got = gdown.download(url=url, output=str(out) + "/", quiet=False, resume=True)
        return 0 if got else 1

    orig = getattr(gf, "_download_and_parse_google_drive_link", None)
    File = getattr(gf, "_GoogleDriveFile", None)
    if orig is None or File is None:
        print(f"この版の gdown（{getattr(gdown, '__version__', '?')}）には対応していません。"
              ".venv/bin/pip install 'gdown>=6,<7' を実行してください", file=sys.stderr)
        return 1

    seen: set[str] = set()
    depth = [0]
    t0 = time.time()

    def guarded(*args, **kw):
        fid = kw.get("folder_id") or (args[1] if len(args) > 1 else "")
        skip = None
        if fid in seen:
            skip = "既に取得済みのフォルダ（ショートカットの循環）"
        elif depth[0] >= MAX_DEPTH:
            skip = f"深さ {MAX_DEPTH} を超えるフォルダ"
        elif len(seen) >= MAX_FOLDERS:
            skip = f"フォルダ数が {MAX_FOLDERS} を超えた"
        elif time.time() - t0 > TIME_LIMIT:
            skip = "時間切れ"
        if skip:
            print(f"  ↷ スキップ: {fid}（{skip}）", file=sys.stderr)
            return File(id=fid, name=".skipped", type=File.TYPE_FOLDER)
        seen.add(fid)
        depth[0] += 1
        try:
            return orig(*args, **kw)
        finally:
            depth[0] -= 1

    gf._download_and_parse_google_drive_link = guarded
    try:
        res = gdown.download_folder(url=url, output=str(out) + "/", quiet=False, resume=True)
    except Exception as e:  # noqa: BLE001
        print(f"取得に失敗しました: {e}", file=sys.stderr)
        return 1
    # スキップしたところに作られた空フォルダを消す
    for p in sorted(out.rglob(".skipped"), key=lambda x: -len(x.parts)):
        try:
            p.rmdir()
        except OSError:
            pass
    return 0 if res is not None else 1


if __name__ == "__main__":
    sys.exit(main())
