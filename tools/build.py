#!/usr/bin/env python3
"""notes/*.xlsx → docs/data/（暗号化済みの問題データ）

流れ: ルールで変換 → 検証（失敗判定）→ 失敗したものだけ DeepSeek で補修 → 再検証 → 暗号化
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import secrets
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from notebook import SHEETS, load_notebook, is_fatal, subject_from_filename, sha  # noqa: E402
from ai_fix import AI  # noqa: E402

from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC  # noqa: E402
from cryptography.hazmat.primitives import hashes  # noqa: E402

ITER = 250_000
SOFT_ISSUES = {"expl_missing", "expl_partial", "option_merged", "empty_option"}


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def derive(password: str, salt: bytes) -> bytes:
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITER).derive(password.encode("utf-8"))


def seal(key: bytes, obj) -> dict:
    iv = secrets.token_bytes(12)
    data = gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)
    return {"iv": b64(iv), "ct": b64(AESGCM(key).encrypt(iv, data, None))}


def unit_sort_key(u: str):
    m = re.match(r"L(\d+)$", u)
    return (0, int(m.group(1)), "") if m else (1, 0, u)


def pick_latest(notes_dir: Path) -> dict[str, Path]:
    latest: dict[str, Path] = {}
    for p in sorted(notes_dir.glob("*.xlsx")):
        if p.name.startswith("~$"):
            continue
        s = subject_from_filename(p)
        if s not in latest or p.stat().st_mtime > latest[s].stat().st_mtime:
            latest[s] = p
    return latest


def main():
    ap = argparse.ArgumentParser()
    root = Path(__file__).resolve().parent.parent
    ap.add_argument("--notes", default=str(root / "notes"))
    ap.add_argument("--out", default=str(root / "docs" / "data"))
    ap.add_argument("--cache", default=str(root / ".cache"))
    ap.add_argument("--no-ai", action="store_true", help="DeepSeekを呼ばない（キャッシュは使う）")
    ap.add_argument("--plain", action="store_true", help="暗号化せずに .cache/plain/ にも書き出す（確認用）")
    args = ap.parse_args()

    password = os.environ.get("QUIZ_PASSWORD", "")
    if len(password) < 8:
        sys.exit("QUIZ_PASSWORD（8文字以上）を .env に設定してください。")
    lecture_n = int(os.environ.get("GEN_LECTURE_QUESTIONS", "0") or 0)
    fix_soft = os.environ.get("AI_FIX_SOFT", "1") != "0"

    notes = pick_latest(Path(args.notes))
    if not notes:
        sys.exit(f"{args.notes} に xlsx がありません。")

    cache_dir = Path(args.cache)
    ai = AI(cache_dir / "ai_cache.json", enabled=not args.no_ai)
    if not args.no_ai and not ai.enabled:
        print("※ DEEPSEEK_API_KEY が未設定のため、AI補修は行いません（キャッシュのみ使用）。")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_bytes(16)
    key = derive(password, salt)

    report_lines = []
    index = {"subjects": [], "built": time.strftime("%Y-%m-%d %H:%M")}
    files_written = set()

    print(f"{'科目':<14}{'過去問':>6}{'ｵﾘｼﾞﾅﾙ':>7}{'記述':>5}{'見取図':>6}{'検査':>5}{'AI講義':>6} | {'ルール':>5}{'AI補修':>6}{'除外':>5}")
    for subject, path in sorted(notes.items()):
        nb = load_notebook(path)
        # 列が見つからないシート → AIで列対応を推定して読み直す
        if nb.sheet_problems:
            overrides = {}
            for kind, title, samples in nb.sheet_problems:
                m = ai.map_columns(kind, title, SHEETS[kind][1], samples)
                if m:
                    overrides[kind] = m
                else:
                    report_lines.append(f"[{subject}] シート「{title}」の列を特定できず読み飛ばしました")
            if overrides:
                nb = load_notebook(path, overrides)

        qs = nb.questions
        need = [q for q in qs if q.kind in ("past", "original", "written")
                and (is_fatal(q.issues) or (fix_soft and set(q.issues) & SOFT_ISSUES))]
        if need:
            ai.fix_questions(need)

        if lecture_n > 0:
            for lec in nb.lectures:
                qs.extend(ai.gen_lecture(subject, lec, lecture_n))

        kept, dropped = [], []
        for q in qs:
            (dropped if is_fatal(q.issues) else kept).append(q)
        # IDの重複（同じ問題が2行ある等）を除く
        seen, uniq = set(), []
        for q in kept:
            if q.id in seen:
                q.id = q.id + "#" + sha(q.stem, str(len(uniq)), n=4)
            seen.add(q.id)
            uniq.append(q)
        kept = uniq

        for q in dropped:
            report_lines.append(f"[{subject}] 除外 {q.label or q.id}: {', '.join(sorted(q.issues))} | {q.raw.get('問題文・選択肢', q.stem)[:60]!r}")
        for q in kept:
            soft = set(q.issues) & SOFT_ISSUES
            if soft:
                report_lines.append(f"[{subject}] 要確認 {q.label}: {', '.join(sorted(soft))}")

        c = Counter(q.kind for q in kept)
        by = Counter(q.fixed_by for q in kept if q.kind in ("past", "original", "written"))
        print(f"{subject:<14}{c['past']:>6}{c['original']:>7}{c['written']:>5}{c['disease']:>6}{c['exam']:>5}{c['lecture']:>6} | "
              f"{by['rule']:>5}{by['ai']:>6}{len(dropped):>5}")

        units = defaultdict(int)
        for q in kept:
            units[q.unit] += 1
        unit_list = [{"id": u, "title": nb.units.get(u, ""), "count": units[u]} for u in sorted(units, key=unit_sort_key)]
        bundle = {"subject": subject, "units": unit_list, "questions": [q.public() for q in kept]}
        fname = f"s_{sha(subject, n=12)}.json"
        (out / fname).write_text(json.dumps(seal(key, bundle)), "utf-8")
        files_written.add(fname)
        index["subjects"].append({"name": subject, "file": fname, "count": len(kept), "units": unit_list,
                                  "source": path.name})
        if args.plain:
            pd = cache_dir / "plain"
            pd.mkdir(parents=True, exist_ok=True)
            (pd / f"{subject}.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=1), "utf-8")

    # 古いファイルを掃除
    for p in out.glob("s_*.json"):
        if p.name not in files_written:
            p.unlink()
    meta = {"v": 1, "kdf": "PBKDF2-SHA256", "iter": ITER, "salt": b64(salt),
            "check": seal(key, {"ok": True}), "index": seal(key, index), "build": sha(str(time.time()), n=8)}
    (out / "meta.json").write_text(json.dumps(meta), "utf-8")

    rp = cache_dir / "build_report.txt"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text("\n".join(report_lines) + "\n", "utf-8")
    print(f"\nAI呼び出し {ai.calls} 回（キャッシュ利用 {ai.cache_hits} 件）")
    n_drop = sum(1 for l in report_lines if " 除外 " in l)
    n_chk = sum(1 for l in report_lines if " 要確認 " in l)
    print(f"除外 {n_drop} 件・要確認 {n_chk} 件 → 詳細: {rp}")


if __name__ == "__main__":
    main()
