"""Google Drive の共有リンク（フォルダ／ファイル）から講義資料を取ってくる。

gdown のフォルダ取得は、一度辿ったフォルダを覚えていないため、
フォルダ同士が互いのショートカットを持っていると（例: 前期 ⇄ 後期）一覧取得が終わらなくなる。
ここでは gdown の内部関数を包んで「同じフォルダは1回だけ」「深さ8まで」にしてから取得する。

また gdown は、手元にあるファイルでも「ファイル名を知るため」に1件ずつ Drive に問い合わせてからスキップする。
フォルダ一覧の時点で保存先は分かるので、手元にあるファイルは問い合わせずに飛ばす（--refresh で取り直し）。

使い方: python tools/gdrive_fetch.py URL 保存先フォルダ [--refresh]
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

MAX_DEPTH = 8
MAX_FOLDERS = 300
TIME_LIMIT = 20 * 60  # 一覧取得にかける最大秒数


def main() -> int:
    refresh = "--refresh" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--refresh"]
    url, out = args[0], Path(args[1])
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

    # フォルダ一覧で gdown が拾わない形のリンク（ショートカットの open?id= など）も拾い、
    # それでも分からないリンクは名前を表示する（黙って抜け落ちないように）
    parse = getattr(gf, "_parse_embedded_folder_view", None)
    if parse is not None:
        import re
        import urllib.parse

        def parse2(*a, **kw):
            name, children = parse(*a, **kw)
            have = {c[0] for c in children}
            sess = kw.get("sess") or a[0]
            fid = kw.get("folder_id") or a[1]
            try:
                import bs4
                res = sess.get("https://drive.google.com/embeddedfolderview?" + urllib.parse.urlencode({"id": fid}),
                               verify=kw.get("verify", True), timeout=kw.get("timeout"))
                soup = bs4.BeautifulSoup(res.text, features="html.parser")
            except Exception:  # noqa: BLE001
                return name, children
            for t in soup.find_all("a"):
                href = t.get("href") or ""
                m = re.search(r"/d/([-\w]{25,})|[?&]id=([-\w]{25,})", href)
                if not m:
                    continue
                cid = m.group(1) or m.group(2)
                if cid in have or cid == fid:
                    continue
                label = t.get_text(strip=True)
                if "/folders/" in href or "folderview" in href:
                    children.append((cid, label, File.TYPE_FOLDER))
                else:
                    children.append((cid, label, "application/octet-stream"))
                have.add(cid)
                print(f"  ＋ gdown が拾わなかったリンクを追加: {label}（{href[:80]}）", file=sys.stderr)
            return name, children

        gf._parse_embedded_folder_view = parse2

    # 手元にあるファイルは Drive に問い合わせない
    real_download = gf.download
    stat = {"skip": 0, "get": 0}

    def fast_download(*a, **kw):
        o = kw.get("output")
        if not refresh and isinstance(o, str) and not o.endswith(("/", "\\")) and Path(o).is_file() and Path(o).stat().st_size > 0:
            stat["skip"] += 1
            return o
        stat["get"] += 1
        return real_download(*a, **kw)

    gf.download = fast_download
    try:
        res = gdown.download_folder(url=url, output=str(out) + "/", quiet=True, resume=not refresh)
    except Exception as e:  # noqa: BLE001
        print(f"取得に失敗しました: {e}", file=sys.stderr)
        print("  ※ ショートカットの元ファイルが「リンクを知っている全員」に共有されていないと取得できません。"
              "元ファイルの持ち主に共有設定を変えてもらうか、ファイルをコピーしてフォルダに置いてください", file=sys.stderr)
        return 1
    # スキップしたところに作られた空フォルダを消す
    for p in sorted(out.rglob(".skipped"), key=lambda x: -len(x.parts)):
        try:
            p.rmdir()
        except OSError:
            pass
    print(f"  取得 {stat['get']} 件／手元にあるためスキップ {stat['skip']} 件（フォルダ {len(seen)} 個）")
    return 0 if res is not None else 1


if __name__ == "__main__":
    sys.exit(main())
