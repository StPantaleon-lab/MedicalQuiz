"""資料の置き場所の確認（./publish.sh --storage）。
前回の publish が書いた .cache/storage.tsv と、Worker の R2 の状態を表示する。"""
import netfix  # noqa: F401,E402  名前解決（DNS）の一時的な失敗に強くする
import csv
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from remote import Remote  # noqa: E402

ROOT = Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent)
NAMES = {"kv": "Worker（KV）", "r2": "R2", "pages": "抜粋（必要なページだけ・KV）", "link": "リンクのみ（置かない）",
         "wait": "科目未定で置いていない", "failed": "置けなかった（取り直す待ち）"}


def main():
    print("■ R2 の設定")
    if not os.environ.get("R2_BUCKET"):
        print("  .env に R2_BUCKET がありません → R2 は使われていません（例: R2_BUCKET=med-quiz-files を書いて ./publish.sh）")
    else:
        print(f"  .env: R2_BUCKET={os.environ['R2_BUCKET']}（上限 R2_MAX_GB={os.environ.get('R2_MAX_GB', '8')}）")
    r = Remote(os.environ.get("WORKER_URL", ""), os.environ.get("WORKER_ADMIN_TOKEN", ""))
    info = r.r2_info()
    if info.get("enabled"):
        items = info.get("items", [])
        print(f"  Worker: R2 につながっています。{len(items)} 個・{sum(x['size'] for x in items) / 2**30:.2f} GB"
              f"（上限 {info.get('max', 0) / 2**30:.1f} GB）")
    else:
        print("  Worker: R2 につながっていません（R2_BUCKET を書いた後の ./publish.sh で、バケット作成と接続を自動で行います。"
              "先に Cloudflare のダッシュボードで R2 を有効にしてください）")
    tsv = ROOT / ".cache" / "storage.tsv"
    if not tsv.exists():
        print("\n（資料の一覧はまだありません。一度 ./publish.sh を実行してください）")
        return
    rows = list(csv.reader(tsv.open(encoding="utf-8"), delimiter="\t"))[1:]
    cnt, mb = defaultdict(int), defaultdict(float)
    by_g = defaultdict(lambda: defaultdict(int))
    for st, m, g, subj, path in rows:
        cnt[st] += 1
        mb[st] += float(m or 0)
        if g:
            by_g[g][st] += 1
    print(f"\n■ 資料の置き場所（前回の publish 時点・{tsv.stat().st_mtime and __import__('time').strftime('%m/%d %H:%M', __import__('time').localtime(tsv.stat().st_mtime))}）")
    for st in ["r2", "kv", "pages", "link", "wait", "failed"]:
        if cnt[st]:
            print(f"  {NAMES[st]:<28} {cnt[st]:>5} 個" + (f"  {mb[st] / 1024:.2f} GB" if mb[st] else ""))
    print("\n■ 資料群ごと")
    for g, d in by_g.items():
        print(f"  {g}: " + "・".join(f"{NAMES[k].split('（')[0]} {v}" for k, v in d.items()))
    big = sorted((r_ for r_ in rows if r_[0] == "kv"), key=lambda r_: -float(r_[1] or 0))[:10]
    if big:
        print("\n■ Worker（KV）に置いている大きい資料")
        for st, m, g, subj, path in big:
            print(f"  {float(m):7.1f} MB  [{subj}] {path}")
    print(f"\n一覧の全部: {tsv}（表計算ソフトで開けます）")


if __name__ == "__main__":
    main()
