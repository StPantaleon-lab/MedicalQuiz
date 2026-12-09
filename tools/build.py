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
from notebook import Option, raw_hash, validate  # noqa: E402
from remote import Remote, notebook_text, norm_for_match, write_supplements  # noqa: E402
import slides as SL  # noqa: E402
import contrib as CB  # noqa: E402
import sheetwatch as SW  # noqa: E402
from merge import Merger  # noqa: E402
from media import Media  # noqa: E402
from memos import Memos, snapshot  # noqa: E402
import qgen as QG  # noqa: E402
import lecq as LQ  # noqa: E402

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


def root_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def apply_override(q, ov) -> bool:
    """サイト上で直した版（AI修正・手修正）を適用する。元のセルが変わっていたら適用しない。"""
    if ov.get("raw_hash") and ov["raw_hash"] != raw_hash(q.raw):
        return False
    d = ov.get("data") or {}
    if isinstance(d, str):
        d = json.loads(d)
    q.kind = d.get("kind", q.kind)
    q.stem = d.get("stem", q.stem)
    if "options" in d:
        q.options = [Option(str(o.get("id", "")), o.get("text", ""), o.get("expl", "")) for o in d["options"]]
    q.answer = [str(a) for a in d.get("answer", q.answer)]
    q.explanation = d.get("explanation", q.explanation)
    q.hint = d.get("hint", q.hint)
    if "images" in d:                    # サイトで足した・外した図（publish 時の画像の後で差し替える）
        q._ov_images = [i for i in d["images"] if isinstance(i, dict) and i.get("id")]
    q.issues = validate(q)
    if "stem" not in d:                  # 図だけの修正（形式はそのまま。AI補修も通常どおり）
        return True
    q.fixed_by = "site"
    if not (len(q.options) == 2 and {o.id for o in q.options} == {"○", "×"}):
        q.flags = [f for f in q.flags if f != "○×"]
    if "修正済" not in q.flags:
        q.flags.append("修正済")
    return True


def find_slide_folder(root: Path, subject: str):
    """slides/〔科目〕/ を探す。完全一致がなければ、科目名の先頭部分と一致するフォルダが1つだけならそれを使う
    （例: 科目「成長と発達_後期」に対して slides/成長と発達/）。"""
    exact = root / subject
    if exact.is_dir():
        return exact
    if not root.is_dir():
        return None
    norm = lambda x: re.sub(r"[\s_・\-]+", "", x)
    ns = norm(subject)
    cands = [d for d in root.iterdir() if d.is_dir() and norm(d.name) and
             (ns.startswith(norm(d.name)) or norm(d.name).startswith(ns))]
    # 他の科目のフォルダと取り合いになるものは除く（例: 「成長と発達」と「成長と発達_後期」が両方ノートにある）
    return cands[0] if len(cands) == 1 else None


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
    ap.add_argument("--no-remote", action="store_true", help="Worker（報告・補足・AI質問の文脈）とやりとりしない")
    args = ap.parse_args()
    _t0 = time.time()
    _lap = [time.time()]

    def lap(name):   # 段階ごとの所要時間を出す（どこが重いかを見る用）
        now = time.time()
        print(f"  ⏱ {name}: {now - _lap[0]:.1f} 秒")
        _lap[0] = now

    # 科目ごとの段階の内訳（最後に重い順に出す）
    spent: dict = defaultdict(float)

    class step:
        def __init__(self, subj, name):
            self.k = (subj, name)

        def __enter__(self):
            self.t = time.time()

        def __exit__(self, *a):
            spent[self.k] += time.time() - self.t

    # 関連ページ・選択肢ごとの参考スライドの結果の控え（問題の文とスライドが前回と同じなら計算しない）
    import pickle
    memo_path = Path(args.cache) / "match_memo.pkl"
    try:
        memo_old = pickle.loads(memo_path.read_bytes())
    except Exception:  # noqa: BLE001
        memo_old = {}
    memo_new: dict = {}

    def memo(key, fn):
        if key in memo_old:
            v = memo_old[key]
        elif key in memo_new:
            v = memo_new[key]
        else:
            v = fn()
        memo_new[key] = v
        return v

    def send_once(name, payload, fn):
        h = sha(payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, sort_keys=True), n=16)
        if sent_old.get(name) == h:
            sent_new[name] = h
            return False
        fn()                      # 送れなかったときは控えを残さない（次回また送る）
        sent_new[name] = h
        return True

    password = os.environ.get("QUIZ_PASSWORD", "")
    if len(password) < 8:
        sys.exit("QUIZ_PASSWORD（8文字以上）を .env に設定してください。")
    lecture_n = int(os.environ.get("GEN_LECTURE_QUESTIONS", "0") or 0)
    fix_soft = os.environ.get("AI_FIX_SOFT", "1") != "0"

    remote = Remote(os.environ.get("WORKER_URL", ""), os.environ.get("WORKER_ADMIN_TOKEN", ""))
    # Worker に送るもののうち、前回と同じ中身は送らない（.cache/sent.json に中身の控えを残す）
    sent_path = Path(args.cache) / "sent.json"
    try:
        sent_old = json.loads(sent_path.read_text()) if not os.environ.get("RESEND_ALL") else {}
    except Exception:  # noqa: BLE001
        sent_old = {}
    if sent_old.get("_url") != (remote.url or ""):
        sent_old = {}
    sent_new = {"_url": remote.url or ""}

    exp = remote.export() if not args.no_remote else {}
    overrides = {o["qid"]: o for o in exp.get("overrides", [])}
    reports = exp.get("reports", [])
    sups_all = exp.get("supplements", [])
    slides_root = Path(os.environ.get("SLIDES_DIR", "") or (root_dir() / "slides"))
    extra_dir = Path(os.environ.get("EXTRA_DIR", "") or (root_dir() / "notes_extra"))
    memos = Memos(Path(os.environ.get("MEMO_DIR", "") or (root_dir() / "ai_memos")))

    notes = pick_latest(Path(args.notes))

    cache_dir = Path(args.cache)
    ai = AI(cache_dir / "ai_cache.json", enabled=not args.no_ai)
    if not args.no_ai and not ai.enabled:
        print("※ DEEPSEEK_API_KEY が未設定のため、AI補修は行いません（キャッシュのみ使用）。")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_bytes(16)
    key = derive(password, salt)

    report_lines = []
    open_by_qid: dict = {}
    for r in reports:
        if r.get("status") != "closed":
            open_by_qid.setdefault(r.get("qid"), []).append(r)
    rep_budget = [int(os.environ.get("REPORT_FIX_MAX", "40") or 40)]   # 1回の publish で AI に直させる報告の上限
    report_fixed, report_failed = [], {}
    ctx_info = {}
    applied_all = set()
    index = {"subjects": [], "built": time.strftime("%Y-%m-%d %H:%M"), "api": remote.url or None,
             "owner": os.environ.get("NOTE_OWNER", "") or None,
             "show_kinds": [k.strip().lower() for k in os.environ.get("SHOW_KINDS", "").split(",") if k.strip()]}
    files_written = set()

    owner = os.environ.get("NOTE_OWNER", "") or "ノート"
    batches = [] if args.no_remote else CB.fetch(remote, root_dir() / "contrib")
    n_sl = CB.route_slides(batches, slides_root, find_slide_folder)
    if n_sl:
        print(f"追加データのうち {n_sl} 件を講義スライドとして登録しました")
    if os.environ.get("CONTRIB_DIR_TEST"):   # 動作確認用: ローカルのフォルダを「追加データ」として読む
        batches += CB.local_batches(Path(os.environ["CONTRIB_DIR_TEST"]))
    # 監視しているスプレッドシート（設定は Worker にある）
    watch_found, watch_status = {}, []
    wcfg = {}
    if not args.no_remote:
        try:
            wcfg = remote.watch_get() or {}
        except Exception as e:  # noqa: BLE001
            print(f"※ スプレッドシート監視の設定を取得できませんでした: {e}")
    if wcfg.get("sheets"):
        wb_, watch_found, watch_status = SW.collect(wcfg, cache_dir, owner)
        batches += wb_
        for st_ in watch_status:
            print(f"スプレッドシート「{st_['name']}」: {st_['msg'] or '変更なし'}")
    live = sorted([b for b in batches if b.status != "removed" and b.paths], key=lambda b: b.at)
    media = Media(cache_dir)
    subjects = sorted(set(notes) | {b.subject for b in live})
    if not subjects:
        sys.exit(f"{args.notes} に xlsx がなく、サイトから追加されたデータもありません。")
    # 講義スライド・参考資料を全科目ぶん先に読む（選択肢ごとの参考スライドは科目をまたいで探すため）
    slide_pre = {}
    for subject in subjects:
        sfolder = find_slide_folder(slides_root, subject)
        if sfolder and sfolder.name != subject:
            print(f"  講義スライド: slides/{subject}/ がないので slides/{sfolder.name}/ を使います（.env の SLIDES_GDRIVE の科目名を「{subject}」にすると確実です）")
        sfolder = sfolder or (slides_root / subject)
        refs = CB.reference_paths([b for b in live if b.subject == subject])
        slide_pre[subject] = (sfolder, SL.load_folder(sfolder, cache_dir / "slides_pdf", extra=refs))
    lap("追加データ・監視シート・講義資料の読み込み")
    # オリジナル問題の自動生成（設定はサイトの設定画面の奥。分野ごとの数・優先する資料）
    qcfg = {} if args.no_remote else (remote.get_cfg_json("qgen", {}) or {})
    if os.environ.get("QGEN_N"):          # .env で全分野の既定数を決めることもできる
        qcfg.setdefault("default", int(os.environ["QGEN_N"]))
    qg = QG.QGen(ai, extra_dir / "generated", qcfg)
    materials_all = []
    gidx = SL.GlobalIndex({s: [f for f in v[1] if f.size <= SL.KV_MAX] for s, v in slide_pre.items()})
    lap("全科目のスライド索引")
    if live:
        print(f"サイトから追加されたデータ {len(live)} 件（取り除き済み {sum(1 for b in batches if b.status == 'removed')} 件）")

    def slide_quiz(subject, nb, where):
        """講義スライドまとめの「引用・解説」列の問題（画像の問題はスライドの該当ページの図を付ける）"""
        out = []
        sfolder, sfiles = slide_pre.get(subject, (None, []))
        if nb.lectures and sfiles and sfolder:
            SL.assign_lectures(sfolder, sfiles, nb.lectures, nb.units)
        for lec in nb.lectures:
            got, rep = LQ.lecture_questions(subject, lec, ai)
            out += got
            report_lines.extend(f"[{subject}] {r}{where}" for r in rep)
        n_img = LQ.attach_slide_images(out, sfiles, rep := [])
        report_lines.extend(f"[{subject}] {r}{where}" for r in rep)
        if out:
            report_lines.append(f"[{subject}] 講義スライド内の問題 {len(out)} 問{where}（スライドから図を付けた {n_img} 問）")
        return out

    def fix_reported(qs):
        """「報告だけ」で送られた（修正版の無い）報告を、Worker の AI で直して修正版にする。直せなかった理由は控えて、同じ報告では呼び直さない。"""
        for q in qs:
            for r in open_by_qid.get(q.id, []):
                if q.id in overrides or rep_budget[0] <= 0:
                    break
                ck = "rep:" + sha(str(r.get("id")), r.get("comment", ""), n=16)
                if ck in ai.cache:
                    continue
                rep_budget[0] -= 1
                payload = {"qid": q.id, "label": q.label, "stem": q.stem, "kind": q.kind, "hint": q.hint,
                           "options": [{"id": o.id, "text": o.text, "expl": o.expl} for o in q.options],
                           "answer": q.answer, "explanation": q.explanation}
                try:
                    res = remote._req("POST", "/admin/reports/fix", {"id": r["id"], "question": payload, "raw": q.raw,
                                                                    "raw_hash": raw_hash(q.raw)}, timeout=120)
                except Exception as e:  # noqa: BLE001
                    report_lines.append(f"[報告] {q.label}: AIでの修正を呼べませんでした（{e}）")
                    continue
                if res.get("ok"):
                    overrides[q.id] = {"qid": q.id, "data": res["data"], "kind": "ai", "raw_hash": raw_hash(q.raw)}
                    report_fixed.append(f"{q.label}（{r.get('comment', '')[:40]}）")
                else:
                    ai.cache[ck] = {"reason": res.get("reason", "")}
                    report_failed[r["id"]] = res.get("reason", "")

    def refine(qs, subject, where):
        """修正版の適用 → 失敗したものだけAI補修 → 出題できないものを除く"""
        if remote.enabled and not args.no_remote and open_by_qid:
            fix_reported(qs)
        applied = []
        for q in qs:
            if q.id in overrides:
                before = snapshot(q)
                if apply_override(q, overrides[q.id]):
                    applied.append(q.id)
                    ov = overrides[q.id]
                    d = ov.get("data") or {}
                    d = json.loads(d) if isinstance(d, str) else d
                    if ov.get("kind") == "ai":
                        memos.fix(subject, q, before, d, "site" + sha(q.id, json.dumps(d, ensure_ascii=False), n=12),
                                  origin="site", comment=d.get("_comment", ""))
        applied_all.update(applied)
        if applied:
            report_lines.append(f"[{subject}] サイトでの修正版を {len(applied)} 問に適用{where}")
        need = [q for q in qs if q.kind in ("past", "original", "written", "kokushi", "cbt")
                and q.fixed_by != "site" and (is_fatal(q.issues) or (fix_soft and set(q.issues) & SOFT_ISSUES and q.kind in ("past", "original")))]
        if need:
            befores = {id(q): snapshot(q) for q in need}
            ai.fixlog = []
            ai.fix_questions(need)
            for q in getattr(ai, "skipped_failed", []):
                f = ai.cache.get("fail:" + "fix:" + sha(json.dumps(q.raw, ensure_ascii=False, sort_keys=True), q.kind, n=16)) or {}
                report_lines.append(f"[{subject}] AI補修を見送り（前回まで {f.get('n')} 回失敗: {f.get('why')}）{q.label or q.id}")
                nonlocal_skipped[0] += 1
            for k, q, it in ai.fixlog:
                if id(q) in befores and q.fixed_by == "ai":
                    memos.fix(subject, q, befores[id(q)], it, k)
        kept, dropped = [], []
        for q in qs:
            (dropped if is_fatal(q.issues) else kept).append(q)
        seen, uniq = set(), []
        for q in kept:
            if q.id in seen:
                q.id = q.id + "#" + sha(q.stem, str(len(uniq)), n=4)
            seen.add(q.id)
            uniq.append(q)
        for q in dropped:
            if getattr(q, "_from_pdf", False) and getattr(q, "_imgs", None) and "no_answer" in q.issues:
                continue        # 画像だけ既存の問題に付ける候補（付けられなかったときに後で報告）
            report_lines.append(f"[{subject}] 除外{where} {q.label or q.id}: {', '.join(sorted(q.issues))} | {q.raw.get('問題文・選択肢', q.stem)[:60]!r}")
        for q in uniq:
            soft = set(q.issues) & SOFT_ISSUES
            if soft:
                report_lines.append(f"[{subject}] 要確認{where} {q.label}: {', '.join(sorted(soft))}")
            q.images = [media.add(*(x if isinstance(x, tuple) else (x, ""))) for x in getattr(q, "_imgs", []) or []]
            if getattr(q, "_ov_images", None) is not None:
                q.images = q._ov_images
                if q.images and "画像" not in q.flags:
                    q.flags.append("画像")
        return uniq, dropped

    nonlocal_skipped = [0]
    print(f"{'科目':<14}{'過去問':>6}{'ｵﾘｼﾞﾅﾙ':>7}{'記述':>5}{'見取図':>6}{'検査':>5}{'AI講義':>6} | {'ルール':>5}{'AI補修':>6}{'除外':>5}{'追加':>5}{'統合':>5}")
    pdf_have = None
    for subject in subjects:
        path = notes.get(subject)
        mg = Merger(subject)
        units, lectures, ctx_parts = {}, [], []
        n_drop = 0
        nb = None
        if path:
            _t = time.time()
            nb = load_notebook(path)
            spent[(subject, "ノートの読み込み")] += time.time() - _t
            # 列が見つからないシート → AIで列対応を推定して読み直す
            if nb.sheet_problems:
                col_map = {}
                for kind, title, samples in nb.sheet_problems:
                    m = ai.map_columns(kind, title, SHEETS[kind][1], samples)
                    if m:
                        col_map[kind] = m
                        memos.columns(subject, kind, title, SHEETS[kind][1], samples, m, sha(kind, title, n=16))
                    else:
                        report_lines.append(f"[{subject}] シート「{title}」の列を特定できず読み飛ばしました")
                if col_map:
                    nb = load_notebook(path, col_map)
            qs = nb.questions
            # 資料からオリジナル問題を作る（ためた分も毎回出題に加える）
            mats = QG.sheet_materials(subject, path, "ノート") + QG.file_materials(subject, slide_pre[subject][1])
            materials_all += qg.material_list(mats)
            try:
                with step(subject, "オリジナル問題（資料の確認・生成）"):
                    qg.run(subject, mats, [q for q in qs if q.kind in ("disease", "exam")])
            except Exception as e:  # noqa: BLE001
                report_lines.append(f"[{subject}] オリジナル問題の自動生成に失敗: {e}")
            qs = qs + qg.load(subject)
            if lecture_n > 0:
                for lec in nb.lectures:
                    qs.extend(ai.gen_lecture(subject, lec, lecture_n))
            with step(subject, "講義スライド内の問題（図の切り出し）"):
                qs = qs + slide_quiz(subject, nb, "")
            with step(subject, "ノートの問題の整理・AI補修"):
                kept, dropped = refine(qs, subject, "")
            n_drop += len(dropped)
            for q in kept:
                mg.add(q, owner, "notes", 0)
            nb_dropped = dropped        # 図の付け先が見つからないときに「ノートにはあるが出題から外れている」と説明するため
            units.update(nb.units)
            lectures += nb.lectures
            ctx_parts.append(f"# 科目「{subject}」の学習ノート\n{notebook_text(path)}")
        if not path:
            mats = QG.file_materials(subject, slide_pre[subject][1])
            materials_all += qg.material_list(mats)
            try:
                qg.run(subject, mats, [])
            except Exception as e:  # noqa: BLE001
                report_lines.append(f"[{subject}] オリジナル問題の自動生成に失敗: {e}")
            gq, _ = refine(qg.load(subject), subject, "（AI生成）")
            for q in gq:
                mg.add(q, owner, "gen", 0)
        n_add = n_mer = 0
        if not path:
            nb_dropped = []
        for bt in [b for b in live if b.subject == subject]:
            with step(subject, "追加データの読み込み（PDF など）"):
                nbs, pqs = CB.load_batch(bt, cache_dir)
            qs = [q for x in nbs for q in x.questions] + pqs + [q for x in nbs for q in slide_quiz(subject, x, f"（追加: {bt.user}）")]
            for q in qs:
                if bt.user != owner:
                    q.seed = ""          # xlsx の演習記録はノートの持ち主の分だけ使う
            with step(subject, "追加データの問題の整理・AI補修"):
                kept, dropped = refine(qs, subject, f"（追加: {bt.user}）")
            n_drop += len(dropped)
            d0 = getattr(mg, "dups", 0)
            _t = time.time()
            for q in kept:
                r = mg.add(q, bt.user, bt.id, bt.at)
                bt.n_q += 1
                bt.n_new += r == "new"
                bt.n_merged += r == "merged"
            spent[(subject, "統合（重複の判定）")] += time.time() - _t
            # 答えが無いなどで使えない PDF の問題でも、画像は対応する既存の問題に付ける（図だけ補う目的の追加）
            n_img = 0
            got, miss = [], []
            for q in dropped:
                if getattr(q, "_from_pdf", False) and getattr(q, "_imgs", None):
                    base = mg.find_similar(q, bt.id)
                    if base is not None:
                        mg.attach_images(q, [media.add(*(x if isinstance(x, tuple) else (x, ""))) for x in q._imgs], bt.id)
                        n_img += 1
                        got.append(f"問{q.source.rsplit('問', 1)[-1]}→{base.label or base.source}")
                    elif "no_answer" in q.issues:
                        miss.append(f"問{q.source.rsplit('問', 1)[-1]}")
                        hid = mg.find_similar(q, bt.id, pool=nb_dropped) if nb_dropped else None
                        if hid is not None:
                            why = f"ノートの「{hid.label}」に当たりますが、その問題は出題から外れています（{', '.join(hid.issues) or '除外'}）。正答を補えば図も付きます"
                        else:
                            near, v = mg.closest(q, mg.qs)
                            why = "同じ年度・問番号／似た文の既存の問題が見つかりませんでした" + (f"（一番近い: {near.label} 一致度 {v:.0%}）" if near is not None and v >= 0.15 else "")
                        report_lines.append(f"[{subject}] 図の付け先なし（追加: {bt.user}） {q.label}: {why} | {getattr(q, '_ox_text', q.stem)[:50]!r}")
            if got:
                report_lines.append(f"[{subject}] 図を付けた（追加: {bt.user}） " + "、".join(got))
            if n_img or miss:
                bt.n_img = n_img
                bt.report.append(f"既存の問題に図を付けた {n_img} 問" + (f"（付け先が見つからない {len(miss)} 問: {'・'.join(miss[:12])}{' ほか' if len(miss) > 12 else ''}）" if miss else ""))
                n_drop -= n_img + len(miss)
            n_add += bt.n_new
            n_mer += bt.n_merged
            n_dup = getattr(mg, "dups", 0) - d0
            if n_dup:
                bt.report.append(f"解説が既存と同じためまとめた {n_dup} 問"
                                 + ("（ほぼ全問が既存と同じ＝同じノートの写しの可能性）" if n_dup >= 0.8 * max(bt.n_q, 1) else ""))
            n_fig_only = len(got) + len(miss)
            if len(dropped) - n_fig_only > 0:
                bt.report.append(f"読み取れず除外 {len(dropped) - n_fig_only} 問")
            if pqs and not getattr(bt, "watch", False):
                ctx_parts.append(f"# 追加データ（{bt.user}・PDFの試験問題）\n" + "\n".join(
                    f"- {q.source}: {q.stem} " + " ".join(f"{o.id}. {o.text}" for o in q.options) + (f" 【正解】{','.join(q.answer)}" if q.answer else "")
                    for q in pqs))
            for x in nbs:
                for u, t in x.units.items():
                    units.setdefault(u, t)
                lectures += [l for l in x.lectures if l["unit"] not in {y["unit"] for y in lectures}]
                ctx_parts.append(f"# 追加データ（{bt.user}）\n{notebook_text(x.path)}")
            report_lines.append(f"[{subject}] 追加データ {bt.id}（{bt.user}）: {bt.n_q} 問（新規 {bt.n_new}・統合 {bt.n_merged}）"
                                + (" / " + " / ".join(bt.report) if bt.report else ""))
        for c in mg.conflicts:
            report_lines.append(f"[{subject}] 要確認 {c}")
        kept = mg.result()

        c = Counter(q.kind for q in kept)
        by = Counter(q.fixed_by for q in kept if q.kind in ("past", "original", "written"))
        print(f"{subject:<14}{c['past'] + c['kokushi'] + c['cbt']:>6}{c['original']:>7}{c['written']:>5}{c['disease']:>6}{c['exam']:>5}{c['lecture']:>6} | "
              f"{by['rule']:>5}{by['ai']:>6}{n_drop:>5}{n_add:>5}{n_mer:>5}")
        nb_units, nb_lectures = units, lectures
        ctx_note = "\n\n".join(ctx_parts)

        # AI質問用の文脈（ノート全文＋講義資料）を Worker に置く
        sfolder, sfiles = slide_pre[subject]
        SL.assign_lectures(sfolder, sfiles, nb_lectures, nb_units)
        ctx_slides = SL.context_text(sfiles)
        slide_meta, slide_match = [], {}
        if sfiles:
            viewable = [f for f in sfiles if f.pdf]
            slides_only = [f for f in viewable if not (f.rel.startswith("追加データ") or f.path.suffix.lower() in SL.DOCS)]
            _t = time.time()
            tf = SL.index_pages(slides_only)
            spent[(subject, "スライドの索引")] += time.time() - _t
            # 表示用 PDF を Worker に置く（内容が同じものは送らない）
            uploaded = set()
            if remote.enabled and not args.no_remote and viewable:
                try:
                    if pdf_have is None:
                        pdf_have = remote.list_pdfs()      # Worker に置いてある PDF の一覧は最初の1回だけ取る
                    have = pdf_have
                    for f in viewable:
                        if f.size > SL.KV_MAX:
                            report_lines.append(f"[{subject}] スライド {f.rel} は {f.size // 1048576}MB で大きすぎるため表示できません（{SL.KV_MAX // 1048576}MB まで。.env の SLIDE_MAX_MB で変えられます）")
                            continue
                        if f.id not in have:
                            print(f"  スライドを送信: {f.rel}（{f.size // 1024}KB{'・分割して送信' if f.size > 24 * 1048576 else ''}）")
                            remote.put_pdf(f.id, f.pdf.read_bytes())
                            have.add(f.id)
                        uploaded.add(f.id)
                except Exception as e:  # noqa: BLE001
                    report_lines.append(f"[{subject}] スライドを Worker に送れませんでした: {e}")
            shown = [f for f in viewable if f.id in uploaded or args.no_remote]
            slide_meta = [{"id": f.id, "name": f.rel, "lec": f.lec, "pages": len(f.pages),
                           **({"ref": 1} if f.rel.startswith("追加データ") or f.path.suffix.lower() in SL.DOCS else {})} for f in shown]
            _ids = {id(g) for g in slides_only}
            sl_shown = [f for f in shown if id(f) in _ids]   # 代表の関連ページは講義スライドから（参考資料は選択肢ごと・メモで使う）
            _t = time.time()
            msig = sha(subject, json.dumps([[f.id, f.lec or ""] for f in sl_shown]), json.dumps([f.id for f in shown]), n=16)
            pos_in_shown = {id(g): i for i, g in enumerate(shown)}
            for q in kept:
                d_ = q.public()

                def calc(d_=d_):
                    m = SL.match_question(d_, sl_shown, tf)
                    # 番号は表示ファイル一覧（shown）の中の位置にそろえる
                    return [[pos_in_shown[id(sl_shown[fi])], p_, s_] for fi, p_, s_ in m]
                m = memo(("m", msig, sha(SL.question_text(d_), d_.get("unit") or "", n=20)), calc)
                if m:
                    slide_match[q.id] = m
            spent[(subject, "問題ごとの関連スライドページ")] += time.time() - _t
            for f in sfiles:
                report_lines.append(f"[{subject}] スライド {f.rel} → {f.lec or '講義不明'}"
                                    f"{'（' + f.how + '）' if f.how else ''}{'' if f.pdf else '［文字のみ・表示なし］'}")
            print(f"  講義スライド {len(sfiles)} ファイル（表示 {len(shown)}）、関連ページ付き {len(slide_match)} 問")
        if remote.enabled and not args.no_remote:
            ctx = ctx_note
            if ctx_slides:
                ctx += f"\n\n# 講義資料（スライド等の元ファイルから抽出）\n{ctx_slides}"
            try:
                with step(subject, "AI質問用の文脈の送信"):
                    send_once(f"ctx/{subject}", ctx, lambda: remote.push_context(subject, ctx))
                ctx_info[subject] = (len(ctx_note), len(ctx_slides))
            except Exception as e:  # noqa: BLE001
                report_lines.append(f"[{subject}] AI質問用の文脈を送れませんでした: {e}")

        # AI補足：本体に取り込まれたものを検出し、別ファイルに書き出す
        sups = [x for x in sups_all if x.get("subject") == subject]
        if sups:
            normed = norm_for_match(ctx_note)
            merged = {x["id"] for x in sups if len(norm_for_match(x.get("body", ""))) >= 20
                      and norm_for_match(x["body"])[:40] in normed}
            byid = {q.id: q for q in kept}
            for x in sups:
                q = byid.get(x.get("qid"))
                x["label"] = q.label if q else ""
            write_supplements(extra_dir / f"{subject}_AI補足.xlsx", subject, sups, merged)
            newly = [i for i in merged if not next((x for x in sups if x["id"] == i), {}).get("merged")]
            try:
                remote.mark_merged(newly)
            except Exception:  # noqa: BLE001
                pass
            report_lines.append(f"[{subject}] AI補足 {len(sups)} 件（取り込み済 {len(merged)}）→ {extra_dir / (subject + '_AI補足.xlsx')}")

        units = defaultdict(int)
        for q in kept:
            units[q.unit] += 1
        unit_list = [{"id": u, "title": nb_units.get(u, ""), "count": units[u]} for u in sorted(units, key=unit_sort_key)]
        pub = []
        n_os = 0
        _t = time.time()
        for q in kept:
            d = q.public()
            if q.id in slide_match:
                d["sl"] = slide_match[q.id]
            # 選択肢ごとの参考スライド（全科目から一番近いページ。サイトで変更可）
            os_ = {}
            for oid, txt in SL.option_texts(d).items():
                hit = memo(("o", gidx.sig, subject, sha(txt, n=20)), lambda txt=txt: (gidx.search(txt, subject) or [None])[0])
                if hit:
                    os_[oid] = hit[:2]
            if os_:
                d["os"] = os_
                n_os += 1
            bt_ = [x for x in getattr(q, "_bt", []) if x != "notes"]
            if bt_:
                d["bt"] = bt_ + (["notes"] if "notes" in getattr(q, "_bt", []) else [])
            pub.append(d)
        spent[(subject, "選択肢ごとの参考スライド")] += time.time() - _t
        if n_os:
            print(f"  選択肢ごとの参考スライドを自動で割り当て: {n_os} 問")
        _t = time.time()
        bundle = {"subject": subject, "units": unit_list, "questions": pub, "slides": slide_meta}
        fname = f"s_{sha(subject, n=12)}.json"
        (out / fname).write_text(json.dumps(seal(key, bundle)), "utf-8")
        files_written.add(fname)
        index["subjects"].append({"name": subject, "file": fname, "count": len(kept), "units": unit_list,
                                  "source": path.name if path else "サイトから追加"})
        if args.plain:
            pd = cache_dir / "plain"
            pd.mkdir(parents=True, exist_ok=True)
            (pd / f"{subject}.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=1), "utf-8")
        spent[(subject, "暗号化・書き出し")] += time.time() - _t

    # 古いファイルを掃除
    for p in out.glob("s_*.json"):
        if p.name not in files_written:
            p.unlink()
    report_lines += qg.report
    for line in qg.report:
        print(line)
    if remote.enabled and not args.no_remote:
        try:
            send_once("cfg/materials", materials_all, lambda: remote.put_cfg_json("materials", materials_all))
            remote.put_cfg_json("qgen_built", int(time.time() * 1000))
        except Exception as e:  # noqa: BLE001
            print(f"※ 資料の一覧を送れませんでした: {e}")
    # スライド内の文字検索（サイトで全科目を検索）用の文字と、読めなかった資料の一覧を Worker に置く
    if remote.enabled and not args.no_remote:
        try:
            for subj, rows in gidx.texts_by_subject().items():
                send_once(f"stext/{subj}", rows, lambda subj=subj, rows=rows: remote.put_cfg_json(f"stext/{subj}", rows))
            remote.put_cfg_json("slide_problems", [{"subject": s, "file": f, "why": why}
                                                   for s, (fo, _) in slide_pre.items() for f, why in SL.PROBLEMS_BY.get(str(fo), [])])
        except Exception as e:  # noqa: BLE001
            print(f"※ スライドの検索用データを送れませんでした: {e}")
    if SL.PROBLEMS:
        print(f"※ 読めなかった資料 {len(SL.PROBLEMS)} 件（サイトの設定画面から「取り直す」を指定できます）:")
        for f, why in SL.PROBLEMS[:20]:
            print(f"   - {f}: {why}")
    meta = {"v": 1, "kdf": "PBKDF2-SHA256", "iter": ITER, "salt": b64(salt),
            "check": seal(key, {"ok": True}), "index": seal(key, index), "build": sha(str(time.time()), n=8)}
    (out / "meta.json").write_text(json.dumps(meta), "utf-8")

    if remote.enabled and not args.no_remote:
        try:
            n_sent, n_img = media.upload(remote)
            if n_img:
                print(f"問題の画像 {n_img} 枚（新しく送信 {n_sent} 枚）")
        except Exception as e:  # noqa: BLE001
            print(f"※ 問題の画像を Worker に送れませんでした: {e}")
        try:
            remote.contrib_report([{"id": b.id, "ok": (b.ok and (b.n_q > 0 or getattr(b, "n_img", 0) > 0)) or getattr(b, "slides_n", 0) > 0, "n_q": b.n_q, "n_new": b.n_new, "n_merged": b.n_merged,
                                    "msg": " / ".join(b.report),
                                    "purge": [] if os.environ.get("KEEP_CONTRIB_PDF") == "1" or not b.ok or b.n_q <= 0 else b.purge}
                                   for b in live if not getattr(b, "watch", False)]
                                  + [{"id": b.id, "touch": True} for b in batches if b.status == "removed"])
        except Exception as e:  # noqa: BLE001
            print(f"※ 追加データの取り込み結果を Worker に書き戻せませんでした: {e}")
        if wcfg.get("sheets"):
            try:
                remote.watch_report(watch_found, watch_status)
                SW.mark_built(cache_dir / "watch", wcfg)
            except Exception as e:  # noqa: BLE001
                print(f"※ スプレッドシート監視の結果を Worker に書き戻せませんでした: {e}")
        try:
            sent_path.write_text(json.dumps(sent_new))
        except Exception:  # noqa: BLE001
            pass
        try:
            remote.push_access(password, owner if owner != "ノート" else "")
        except Exception as e:  # noqa: BLE001
            print(f"※ Worker にパスワード情報を送れませんでした: {e}")
    n_open = memos.open_count()
    if memos.written or n_open:
        print(f"AI補修メモ: 新規 {memos.written} 件／未対応 {n_open} 件（{memos.root}）→ ./publish.sh --memos で Claude に渡す zip を作れます")
    for subj, (a, b) in ctx_info.items():
        print(f"AI質問の文脈: {subj} ノート約{a // 1000}千字" + (f"＋講義資料 約{b // 1000}千字" if b else "（講義資料なし）"))
    open_reports = [r for r in reports if r.get("status") != "closed"]
    # 修正版がビルドに取り込まれた報告は閉じる
    done = [r["id"] for r in open_reports if r.get("qid") in applied_all]
    if done and remote.enabled:
        try:
            remote._req("POST", "/admin/reports/close", {"ids": done})
        except Exception:  # noqa: BLE001
            pass
    if report_fixed:
        print(f"不備の報告 {len(report_fixed)} 件を AI で直しました")
        report_lines += [f"[報告] AIで修正: {x}" for x in report_fixed]
    for r in open_reports:
        if r.get("qid") in applied_all:
            continue
        why = report_failed.get(r.get("id")) or (ai.cache.get("rep:" + sha(str(r.get("id")), r.get("comment", ""), n=16)) or {}).get("reason")
        state = "修正版あり" if r.get("qid") in overrides else (f"未修正（AI: {why}）→ サイトの「不備を報告・修正」→「手で直す」で直せます" if why else "未修正（問題が見つからない／publish で未処理）")
        report_lines.append(f"[報告] {r.get('subject', '')} {r.get('label') or r.get('qid')}（{r.get('by', '')}）: {r.get('comment', '')} → {state}")

    lap("科目ごとの問題作成・スライド対応付け・暗号化・書き出し")
    by_name: dict = defaultdict(float)
    for (sj, nm), v in spent.items():
        by_name[nm] += v
    print("    内訳（全科目の合計）: " + "、".join(f"{nm} {v:.1f}秒" for nm, v in sorted(by_name.items(), key=lambda x: -x[1]) if v >= 0.5))
    top = sorted(spent.items(), key=lambda x: -x[1])[:6]
    print("    重い順: " + "、".join(f"{sj}／{nm} {v:.1f}秒" for (sj, nm), v in top if v >= 0.5))
    try:
        memo_path.write_bytes(pickle.dumps(memo_new))
    except Exception:  # noqa: BLE001
        pass
    print(f"  ⏱ ビルド合計: {time.time() - _t0:.1f} 秒")
    rp = cache_dir / "build_report.txt"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text("\n".join(report_lines) + "\n", "utf-8")
    print(f"\nAI呼び出し {ai.calls} 回（キャッシュ利用 {ai.cache_hits} 件"
          + (f"、失敗続きのため見送り {nonlocal_skipped[0]} 件 → 再挑戦は ./publish.sh --retry-ai" if nonlocal_skipped[0] else "") + "）")
    n_drop = sum(1 for l in report_lines if " 除外 " in l)
    n_chk = sum(1 for l in report_lines if " 要確認 " in l)
    if open_reports:
        print(f"サイトからの不備報告 {len(open_reports)} 件（うち修正版あり {sum(1 for r in open_reports if r.get('qid') in overrides)} 件）")
    print(f"除外 {n_drop} 件・要確認 {n_chk} 件 → 詳細: {rp}")


if __name__ == "__main__":
    main()
