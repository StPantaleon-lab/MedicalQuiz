"""Google Drive の共有リンク（フォルダ／ファイル）から講義資料を取ってくる。

gdown のフォルダ取得は、一度辿ったフォルダを覚えていないため、
フォルダ同士が互いのショートカットを持っていると（例: 前期 ⇄ 後期）一覧取得が終わらなくなる。
ここでは gdown の内部関数を包んで「同じフォルダは1回だけ」「深さ8まで」にしてから取得する。

また gdown は、手元にあるファイルでも「ファイル名を知るため」に1件ずつ Drive に問い合わせてからスキップする。
フォルダ一覧の時点で保存先は分かるので、手元にあるファイルは問い合わせずに飛ばす（--refresh で取り直し）。

取れなかったファイル・中身が壊れている（Drive の「アクセス集中」ページが保存された等）ファイルは
保存先の .drive_status.json に記録し、次回は自動でもう一度取りにいく。
特定のファイルを取り直したいときは --refetch "名前の一部"（複数可）。

使い方: python tools/gdrive_fetch.py URL 保存先フォルダ [--refresh] [--refetch 名前の一部 ...]
"""
from __future__ import annotations

import netfix  # noqa: F401,E402  名前解決（DNS）の一時的な失敗に強くする
import json
import os
import sys
import time
from pathlib import Path

MAGIC = {".pdf": b"%PDF", ".pptx": b"PK", ".docx": b"PK", ".xlsx": b"PK", ".xlsm": b"PK", ".odp": b"PK", ".zip": b"PK"}


def broken(p: Path) -> str:
    """手元のファイルが壊れていれば理由を返す（空・HTMLページ・形式の頭が違う）。"""
    try:
        if p.stat().st_size == 0:
            return "空のファイル"
        head = p.open("rb").read(512)
    except OSError as e:
        return str(e)
    low = head.lstrip().lower()
    if low.startswith((b"<!doctype html", b"<html")):
        return "ファイルではなく Drive のページ（アクセス集中・権限なし など）が保存されていた"
    m = MAGIC.get(p.suffix.lower())
    if m and not head.startswith(m):
        return f"{p.suffix} の形式ではない（途中で切れた可能性）"
    return ""

MAX_DEPTH = 8
MAX_FOLDERS = 300
TIME_LIMIT = 20 * 60  # 一覧取得にかける最大秒数


def main() -> int:
    refresh = "--refresh" in sys.argv
    argv, args, pats = sys.argv[1:], [], []
    while argv:
        a = argv.pop(0)
        if a == "--refresh":
            continue
        if a == "--refetch":
            if argv:
                pats += [x.strip() for x in argv.pop(0).split(";") if x.strip()]
            continue
        args.append(a)
    url, out = args[0], Path(args[1])
    out.mkdir(parents=True, exist_ok=True)
    stp = out / ".drive_status.json"
    try:
        status = json.loads(stp.read_text("utf-8"))
    except (OSError, ValueError):
        status = {}
    failed: dict = status.get("failed", {})
    # 前に取れなかったファイルは、取り直しの指定（サイトの「取り直す」・--refetch）があるまで取りにいかない
    for k in [k for k in failed if pats and any(x in k for x in pats)]:
        failed.pop(k)
    # 取り直し指定（名前の一部）に当たる手元のファイルは消して取り直す
    if pats:
        for f in out.rglob("*"):
            rel = str(f.relative_to(out))
            if f.is_file() and not f.name.startswith(".") and any(x in rel for x in pats):
                print(f"  ↻ 取り直し: {rel}", file=sys.stderr)
                f.unlink()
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
    shortcuts: list = []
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
                # gdown が拾わない「open?id=」の形はショートカット。ショートカット自体はダウンロードできず
                # （「Only the owner and editors can download」になる）、リンク先は元の場所から取っているので飛ばす
                if "open?id=" in href and os.environ.get("GDRIVE_SHORTCUTS", "0") != "1":
                    shortcuts.append(label)
                    have.add(cid)
                    continue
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
    new_fail: set = set()
    stat = {"skip": 0, "get": 0}

    def fast_download(*a, **kw):
        o = kw.get("output")
        rel = ""
        if isinstance(o, str) and not o.endswith(("/", "\\")):
            po = Path(o)
            try:
                rel = str(po.relative_to(out))
            except ValueError:
                rel = po.name
            if po.is_file():
                why = broken(po)
                if why:
                    print(f"  ↻ 壊れているので取り直し: {rel}（{why}）", file=sys.stderr)
                    po.unlink()
                elif not refresh and rel not in failed:
                    stat["skip"] += 1
                    return o
        if rel and rel in failed and not refresh:
            stat["skip"] += 1
            return o
        stat["get"] += 1
        try:
            got = real_download(*a, **kw)
        except Exception as e:  # noqa: BLE001
            new_fail.add(rel or str(o))
            failed[rel or str(o)] = {"url": kw.get("url", ""), "err": str(e)[:300], "at": int(time.time()),
                                     "n": (failed.get(rel) or {}).get("n", 0) + 1}
            raise
        if got and Path(got).is_file():
            why = broken(Path(got))
            if why:
                failed[rel or Path(got).name] = {"url": kw.get("url", ""), "err": why, "at": int(time.time()),
                                                 "n": (failed.get(rel) or {}).get("n", 0) + 1}
                Path(got).unlink()
                print(f"  ✗ 取得したが壊れていた: {rel}（{why}）", file=sys.stderr)
                return got
        failed.pop(rel, None)
        return got

    gf.download = fast_download
    res, err = None, None
    try:
        res = gdown.download_folder(url=url, output=str(out) + "/", quiet=True, resume=not refresh)
    except Exception as e:  # noqa: BLE001
        err = e
    finally:
        if shortcuts:  # 以前ショートカットを取りに行って失敗した記録は消す（もう取りに行かない）
            sc = set(shortcuts)
            for k in [k for k in failed if Path(k).name in sc or Path(k).stem in sc]:
                failed.pop(k)
        status["failed"] = failed
        status["at"] = int(time.time())
        try:
            stp.write_text(json.dumps(status, ensure_ascii=False, indent=1), "utf-8")
        except OSError:
            pass
    if failed:
        # 今回新しく失敗したものだけ並べる（前回までの分は取りに行っていないので、件数だけ）
        old_n = len([k for k in failed if k not in new_fail])
        nodl = [k for k in new_fail if "Only the owner and editors" in failed.get(k, {}).get("err", "")]
        if new_fail:
            print(f"  ✗ 今回取得できなかったファイル {len(new_fail)} 件:", file=sys.stderr)
            for k in list(new_fail)[:30]:
                e_ = failed.get(k, {}).get("err", "")
                why = "ダウンロードできない（ショートカット、または閲覧者のダウンロード禁止）" if "Only the owner and editors" in e_ else e_[:120]
                print(f"     - {k}: {why}", file=sys.stderr)
        if old_n:
            print(f"  （前回までに取得できなかった {old_n} 件は取りに行っていません。サイトの設定画面の「取り直す」で再挑戦できます）", file=sys.stderr)
        if nodl:
            print("  ※「ダウンロードできない」は、Drive のショートカットか、元ファイルで閲覧者のダウンロードが禁止されているものです。"
                  "ショートカットなら元のファイルは元の場所から取れているので、そのままで構いません", file=sys.stderr)
    if err is not None and not failed:
        print(f"取得に失敗しました: {err}", file=sys.stderr)
        return 1
    # スキップしたところに作られた空フォルダを消す
    for p in sorted(out.rglob(".skipped"), key=lambda x: -len(x.parts)):
        try:
            p.rmdir()
        except OSError:
            pass
    print(f"  取得 {stat['get']} 件／手元にあるためスキップ {stat['skip']} 件（フォルダ {len(seen)} 個）"
          + (f"／ショートカット {len(shortcuts)} 件は飛ばしました（リンク先は元の場所から取得。取りに行くなら GDRIVE_SHORTCUTS=1）" if shortcuts else ""))
    return 0 if (res is not None or failed) else 1


if __name__ == "__main__":
    sys.exit(main())
