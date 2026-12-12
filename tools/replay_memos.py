"""AI補修メモの「元の行」を、いまのルール処理にもう一度通して確かめる（Claude がルールを足したあとの確認用）。

使い方:
    python tools/replay_memos.py [ai_memos のフォルダ] [--all] [--mark "ルールの説明"]
  既定は「未対応」のメモだけ。--all で対応済みも含めて回帰確認。
  --mark を付けると、ルールだけで出題できるようになったメモ（解消）の先頭行を「対応済み」に書き換える。
判定:
    解消   … ルールだけで FATAL な不備がなくなり、AI の結果と問題文・選択肢・正解が一致
    差異   … ルールだけで出題はできるが、AI の結果と食い違う（どちらが正しいか目で確認）
    未解消 … まだ AI が必要
"""
from __future__ import annotations

import json
import re
import sys
import time
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from notebook import expand_past, _original_question, validate, is_fatal, det  # noqa: E402
from memos import STATUS_RE  # noqa: E402

SOFT_ISSUES = {"expl_missing", "expl_partial", "option_merged", "empty_option"}  # build.py と同じ


def blocks(text: str) -> list:
    return [json.loads(b) for b in re.findall(r"```json\n(.*?)\n```", text, re.S)]


def norm(s) -> str:
    return re.sub(r"\s+", "", det(str(s or "")))


def run(path: Path) -> tuple[str, str]:
    t = path.read_text("utf-8")
    if "列の対応付け" in t.split("\n", 3)[1]:
        return "列", "列の対応付けは notebook.SHEETS の別名で対応（replay なし）"
    m = re.search(r"問題ID: `([^`]+)`", t)
    b = blocks(t)
    if not m or len(b) < 3 or not b[0]:
        return "不明", "メモに再現用の情報がありません"
    qid, src, ai = m.group(1), b[0], b[2]
    subject = qid.split("|", 1)[0]
    if src["maker"] == "past":
        qs = expand_past(subject, src["row"])
    else:
        qs = [_original_question(subject, src["row"], src.get("index", 0))]
    q = next((x for x in qs if x.id == qid), None)
    if q is None and len(qs) >= 2 and not any(is_fatal(x.issues or validate(x)) for x in qs):
        return "解消", f"{len(qs)} 問に分割して出題（小問ごとに新しいID）"
    if q is None:
        return "未解消", f"同じIDの問題ができません（{len(qs)} 問に分割: {[x.id.split('|')[-1] for x in qs][:6]}）"
    issues = q.issues or validate(q)
    if is_fatal(issues):
        return "未解消", "残る不備: " + ", ".join(sorted(issues))
    # publish では「解説の欠け」なども AI に送る（AI_FIX_SOFT=1 が既定）ので、それが残っていれば未解消
    soft = sorted(set(issues) & SOFT_ISSUES)
    if soft:
        return "未解消", "残る不備（解説など）: " + ", ".join(soft)
    if ai.get("written") or ai.get("kind") == "written":
        return ("解消" if q.kind == "written" or q.fmt == "written" else "差異"), f"ルール: kind={q.kind} fmt={q.fmt}"
    a_opts = [(str(o.get("id")), norm(o.get("text"))) for o in ai.get("options", [])]
    r_opts = [(o.id, norm(o.text)) for o in q.options]
    diffs = []
    if norm(ai.get("stem")) and norm(ai.get("stem")) != norm(q.stem):
        diffs.append("問題文")
    if a_opts != r_opts:
        diffs.append(f"選択肢（AI {len(a_opts)}個／ルール {len(r_opts)}個）")
    if sorted(map(str, ai.get("answer", []))) != sorted(q.answer):
        diffs.append(f"正解（AI {ai.get('answer')}／ルール {q.answer}）")
    return ("解消" if not diffs else "差異"), ("一致" if not diffs else "食い違い: " + "、".join(diffs)) 


def main():
    args = [a for a in sys.argv[1:]]
    show_all = "--all" in args
    mark = None
    if "--mark" in args:
        i = args.index("--mark")
        mark = args[i + 1]
        del args[i:i + 2]
    args = [a for a in args if not a.startswith("--")]
    root = Path(args[0]) if args else Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent) / "ai_memos"
    rows = []
    for p in sorted(root.rglob("*.md")):
        first = p.read_text("utf-8", errors="ignore").split("\n", 1)[0]
        st = STATUS_RE.match(first)
        state = st.group(1) if st else "?"
        if not show_all and state != "未対応":
            continue
        res, why = run(p)
        rows.append((res, state, p, why))
        if mark and res == "解消" and state == "未対応":
            body = p.read_text("utf-8").split("\n", 1)[1]
            p.write_text(f"<!-- STATUS: 対応済み {time.strftime('%Y-%m-%d')} | ルール: {mark} -->\n{body}", "utf-8")
    for res, state, p, why in rows:
        print(f"{res:<4} [{state}] {p.relative_to(root)}\n      {why}")
    from collections import Counter
    print("集計:", dict(Counter(r[0] for r in rows)))


if __name__ == "__main__":
    main()
