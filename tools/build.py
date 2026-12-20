#!/usr/bin/env python3
"""notes/*.xlsx → docs/data/（暗号化済みの問題データ）

流れ: ルールで変換 → 検証（失敗判定）→ 失敗したものだけ DeepSeek で補修 → 再検証 → 暗号化
"""
from __future__ import annotations

import netfix  # noqa: F401,E402  名前解決（DNS）の一時的な失敗に強くする
import argparse
import base64
import gzip
import hashlib
import copy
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
from remote import KVQuota, Remote, notebook_text, norm_for_match, write_supplements  # noqa: E402
import slides as SL  # noqa: E402
import resources as RS  # noqa: E402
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


SPLIT_BYTES = int(float(os.environ.get("SPLIT_MB", "25")) * 1048576)  # 1ファイルの目安（暗号化・base64 で約 1.4 倍になる）


def derive(password: str, salt: bytes) -> bytes:
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITER).derive(password.encode("utf-8"))


def seal(key: bytes, obj) -> dict:
    iv = secrets.token_bytes(12)
    data = gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)
    return {"iv": b64(iv), "ct": b64(AESGCM(key).encrypt(iv, data, None))}


def unseal(key: bytes, blob: dict):
    data = AESGCM(key).decrypt(base64.b64decode(blob["iv"]), base64.b64decode(blob["ct"]), None)
    return json.loads(gzip.decompress(data).decode("utf-8"))


def root_dir() -> Path:
    return Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent)


def apply_override(q, ov) -> bool:
    """サイト上で直した版（AI修正・手修正）を適用する。元のセルが変わっていたら適用しない。"""
    if ov.get("raw_hash") and ov["raw_hash"] != raw_hash(q.raw):
        return False
    d = ov.get("data") or {}
    if isinstance(d, str):
        d = json.loads(d)
    if isinstance(d.get("parts"), list) and d["parts"]:   # サイトで複数の問題に分割（refine で展開）
        q._parts = d["parts"]
        return True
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


class _Rel:
    """科目の自動割当に渡す（パスと文字だけ）"""
    def __init__(self, rel, pages):
        self.rel, self.pages = rel, pages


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


def load_glossary(notes: dict | None = None) -> list:
    """単語帳の元データ。①学習ノートの「用語集」シート（指示書E）②glossary/*.json を合わせる。
    1語 = {term, en, aliases, kind, tags, short, body}。同じ見出し語は1つにまとめ、分野（科目）を足し、空いている欄を埋める"""
    from notebook import load_glossary_sheet
    root = Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent)
    src = []
    for subj, path in sorted((notes or {}).items()):
        if path:
            src += load_glossary_sheet(Path(path), subj)
    for f in sorted((root / "glossary").glob("*.json")):
        try:
            data = json.loads(f.read_text("utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"  ※ 単語帳 {f.name} を読めません: {e}")
            continue
        for e in data.get("entries", data) if isinstance(data, dict) else data:
            tags = e.get("tags") or ([data.get("tag")] if isinstance(data, dict) and data.get("tag") else [])
            src.append({**e, "tags": tags})
    import unicodedata
    key = lambda t: re.sub(r"\s+", "", unicodedata.normalize("NFKC", t))  # noqa: E731
    out, by = [], {}
    for e in src:
        term = str(e.get("term", "")).strip()
        if not term:
            continue
        x = by.get(key(term))
        if x is None:
            x = {"id": e.get("id") or "g:" + sha(term + "|" + str(e.get("kind", "")), n=12), "term": term, "en": "",
                 "aliases": [], "kind": "", "tags": [], "short": "", "body": ""}
            by[key(term)] = x
            out.append(x)
        for k in ("en", "kind", "short", "body"):
            if not x[k] and e.get(k):
                x[k] = str(e[k]).strip()
        for k in ("aliases", "tags"):
            for v in e.get(k) or []:
                if v and v not in x[k] and v != term:
                    x[k].append(v)
    noen = [x["term"] for x in out if not x["en"]]
    if noen:
        print(f"  ※ 単語帳: 英語・正式名称がない語 {len(noen)}（例: {'、'.join(noen[:8])}）")
    return out


def _find_slide(files, name: str):
    """「1_新生児・未熟児①.pdf」のようなファイル名から資料を探す（拡張子・全角半角・空白の違いは無視）"""
    import unicodedata
    def key(x):
        x = unicodedata.normalize("NFKC", str(x)).lower()
        x = re.sub(r"\.(pdf|pptx?|docx?)$", "", x)
        return re.sub(r"\s+", "", x)
    k = key(name)
    for f in files:
        if key(Path(f.rel).name) == k:
            return f
    for f in files:
        if k and k in key(f.rel):
            return f
    return None


def main():
    ap = argparse.ArgumentParser()
    root = Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent)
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
    import shikaku   # 資格の学習まとめ（過去問ログのある xlsx）は、試験ごとのノートに分ける
    notes = shikaku.expand(notes, Path(args.cache))

    cache_dir = Path(args.cache)
    ai = AI(cache_dir / "ai_cache.json", enabled=not args.no_ai)
    ai.select(exp.get("ai", ""))
    if not args.no_ai and not ai.enabled:
        print("※ AI の API キー（GROQ_API_KEY・SHAAR_KEY・DEEPSEEK_API_KEY）が未設定のため、AI補修は行いません（キャッシュのみ使用）。")
    elif not args.no_ai:
        from ai_fix import NAMES as _AIN
        print("AI: " + " → ".join(_AIN[n] for n in ai.order) + "（呼べないときは次へ）")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    # 鍵（salt）は前回と同じものを使う。publish のたびに変えると、公開の入れ替わり中に
    # 新しい meta.json と古い科目データが混ざったとき復号できず、サイトが空になる
    salt_f = Path(args.cache) / "site_salt.bin"
    try:
        salt = salt_f.read_bytes()
        assert len(salt) == 16
    except Exception:  # noqa: BLE001
        salt = secrets.token_bytes(16)
        salt_f.parent.mkdir(parents=True, exist_ok=True)
        salt_f.write_bytes(salt)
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
    # 科目データの置き場: R2 が使えれば R2（GitHub には目次の meta.json だけ）。SITE_STORE=github で従来どおり
    site_have = None
    if remote.enabled and not args.no_remote and os.environ.get("SITE_STORE", "auto").lower() != "github":
        site_have = remote.site_list()
    site_used, site_sent = set(), 0

    def write_bundle_gh(stem: str, obj) -> str:
        name = f"{stem}.json"
        (out / name).write_text(json.dumps(seal(key, obj)), "utf-8")
        files_written.add(name)
        return name

    def write_bundle(stem: str, obj) -> tuple:
        """暗号化して書く。→ (ファイル名, "r2" か "gh")。R2 に送れなければ docs/data に置く"""
        nonlocal site_sent
        raw = json.dumps(seal(key, obj)).encode("utf-8")
        if site_have is not None:
            name = f"{stem}_{hashlib.sha1(raw).hexdigest()[:10]}.json"
            # 同じ中身なら前回のファイルを使う（暗号化は毎回 iv が変わるので、平文のハッシュで判定）
            pk = hashlib.sha1(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            old = site_map.get(stem)
            if old and old[0] == pk and old[1] in site_have:
                site_used.add(old[1]); site_new[stem] = old
                return old[1], "r2"
            try:
                remote.put_site(name, raw)
                site_used.add(name); site_new[stem] = (pk, name); site_sent += 1
                return name, "r2"
            except Exception as e:  # noqa: BLE001
                print(f"  ※ 科目データを R2 に置けませんでした（GitHub に置きます）: {e}")
        name = f"{stem}.json"
        (out / name).write_bytes(raw)
        files_written.add(name)
        return name, "gh"

    site_map_f = Path(args.cache) / "site_files.json"
    try:
        site_map = {k: tuple(v) for k, v in json.loads(site_map_f.read_text("utf-8")).items()}
    except Exception:  # noqa: BLE001
        site_map = {}
    site_new: dict = {}

    owner = os.environ.get("NOTE_OWNER", "") or "ノート"
    # パスワード情報は最初に送る（後半で KV の上限に達しても、ログインできなくならないように）。中身が同じなら送らない
    domain = os.environ.get("SITE_DOMAIN", "").strip()   # 分野（医学／資格試験など）。AI の前置きに使う。空なら医学
    acc_sig = hashlib.sha256(f"{password}\0{owner}\0{domain}".encode()).hexdigest()[:16]
    if remote.enabled and not args.no_remote:
        if sent_old.get("_access") == acc_sig:
            sent_new["_access"] = acc_sig
        else:
            try:
                remote.push_access(password, owner if owner != "ノート" else "", domain)
                sent_new["_access"] = acc_sig
            except Exception as e:  # noqa: BLE001
                print(f"※ Worker にパスワード情報を送れませんでした: {e}")
    if remote.enabled and not args.no_remote:   # KV 上限のとき一時退避された画像・添付を、正式に KV へ
        fl = remote.flush_blobs()
        if fl and (fl.get("moved") or fl.get("left")):
            print(f"一時保存の画像・添付: {fl.get('moved', 0)} 件を正式に反映" + (f"（まだ {fl['left']} 件は KV の上限のため次回へ）" if fl.get("left") else ""))
    _t0 = time.time()
    sub_t: dict = {}

    def sub(name):   # 読み込み段階の内訳
        sub_t[name] = sub_t.get(name, 0) + time.time() - _t0_[0]
        _t0_[0] = time.time()
    _t0_ = [_t0]
    batches = [] if args.no_remote else CB.fetch(remote, root_dir() / "contrib")
    sub("追加データの取得")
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
            if not st_.get("ok", True):   # 読めたものは上の「監視シート」の行で出ているので、問題があったときだけ
                print(f"スプレッドシート「{st_['name']}」: {st_['msg'] or '変更なし'}")
    sub("監視シート")
    live = sorted([b for b in batches if b.status != "removed" and b.paths], key=lambda b: b.at)
    media = Media(cache_dir)
    subjects = sorted(set(notes) | {b.subject for b in live})
    if not subjects:
        sys.exit(f"{args.notes} に xlsx がなく、サイトから追加されたデータもありません。")
    # 講義スライド・参考資料を全科目ぶん先に読む（選択肢ごとの参考スライドは科目をまたいで探すため）
    #   スライド参照: slides/ の下全部（slides/〔科目〕/ の昔の置き方と、SLIDES_ROOT で取った slides/_root/）
    #   ほかの資料群: RESOURCES（resources/〔名前〕/ や手元のフォルダ）
    #   科目は「フォルダ名・ファイル名 → 内容 → 同じフォルダの多数派」で自動で決め、サイトでの手動割当を上書きで使う
    res_assign = {} if args.no_remote else (remote.get_cfg_json("resassign", {}) or {})
    groups_ = RS.groups()
    sub_dirs = {}
    for subject in subjects:
        sfolder = find_slide_folder(slides_root, subject)
        if sfolder and sfolder.name != subject:
            print(f"  講義スライド: slides/{subject}/ がないので slides/{sfolder.name}/ を使います")
        if sfolder:
            sub_dirs.setdefault(sfolder.name, subject)
    cat_files = []          # サイトで科目を付け替えられる資料の一覧（[資料群, ファイル, 自動の科目, 根拠]）
    fixed_text: dict = defaultdict(str)
    loose = []              # 科目フォルダの外（_root・科目に当たらないフォルダ）
    if slides_root.is_dir():
        for top in sorted(x for x in slides_root.iterdir() if x.is_dir() and not x.name.startswith(".")):
            fs = SL.load_folder(top, cache_dir / "slides_pdf")
            for f in fs:
                f.full = (top.name + "/" + f.rel) if top.name != "_root" else f.rel
            if top.name in sub_dirs:
                for f in fs:
                    cat_files.append([RS.SLIDES, f, sub_dirs[top.name], f"slides/{top.name}/ フォルダ"])
                    fixed_text[sub_dirs[top.name]] += " " + " ".join(f.pages)[:20000]
            else:
                loose += fs
    sub("講義資料の読み込み")

    def auto_assign_m(fs_, subjects_, fixed_):  # 資料・科目・手がかりの文字が前回と同じなら、前回の自動割当を使う
        k_ = ("auto", sha(json.dumps([sorted((f.full, f.id or sha("".join(f.pages), n=12)) for f in fs_), sorted(subjects_),
                                       {a: sha(b, n=12) for a, b in sorted(fixed_.items())}], ensure_ascii=False), n=20))
        return memo(k_, lambda: RS.auto_assign([_Rel(f.full, f.pages) for f in fs_], subjects_, fixed_))
    if loose:
        auto = auto_assign_m(loose, subjects, fixed_text)
        for f in loose:
            a = auto.get(f.full, ("", ""))
            cat_files.append([RS.SLIDES, f, a[0], a[1]])
    for g in groups_[1:]:
        if not (g.dir and g.dir.is_dir()):
            if g.url:
                print(f"  資料群「{g.name}」: まだ取り込んだ資料がありません（{g.dir}）")
            continue
        fs = SL.load_folder(g.dir, cache_dir / "slides_pdf")
        for f in fs:
            f.full = f.rel
        auto = auto_assign_m(fs, subjects, fixed_text)
        for f in fs:
            a = auto.get(f.full, ("", ""))
            cat_files.append([g.key, f, a[0], a[1]])
    for row in cat_files:      # サイトでの手動割当（「-」は使わない）
        row.append(RS.effective(res_assign, row[0], row[1].full, row[2]))
    res_pre: dict = defaultdict(lambda: defaultdict(list))   # 資料群 → 科目 → ファイル
    _dup = set()
    for gk, f, a, why, eff in cat_files:
        if eff and eff != "-" and eff in subjects and (gk, eff, f.id or f.full) not in _dup:   # 同じ中身は1回だけ
            _dup.add((gk, eff, f.id or f.full))
            res_pre[gk][eff].append(f)
    slide_pre = {}
    for subject in subjects:
        sfolder = find_slide_folder(slides_root, subject) or (slides_root / subject)
        refs = CB.reference_paths([b for b in live if b.subject == subject])
        extra = SL.load_folder(slides_root / "\0none", cache_dir / "slides_pdf", extra=refs) if refs else []
        for f in extra:
            f.full = f.rel
        slide_pre[subject] = (sfolder, list(res_pre[RS.SLIDES].get(subject, [])) + extra)
    n_un = sum(1 for r in cat_files if not r[4])
    if cat_files:
        print(f"  資料: {len(cat_files)} 個（" + "・".join(f"{g.name} {sum(1 for r in cat_files if r[0] == g.key)}" for g in groups_
                                                    if any(r[0] == g.key for r in cat_files))
              + (f"。科目が決まらない {n_un} 個はサイトの設定画面「資料の割当」で選べます" if n_un else "") + "）")
    sub("資料の科目の自動割当など")
    lap("追加データ・監視シート・講義資料の読み込み")
    print("    内訳: " + "、".join(f"{k} {v:.1f}秒" for k, v in sorted(sub_t.items(), key=lambda x: -x[1])))
    # オリジナル問題の自動生成（設定はサイトの設定画面の奥。分野ごとの数・優先する資料）
    qcfg = {} if args.no_remote else (remote.get_cfg_json("qgen", {}) or {})
    if os.environ.get("QGEN_N"):          # .env で全分野の既定数を決めることもできる
        qcfg.setdefault("default", int(os.environ["QGEN_N"]))
    qg = QG.QGen(ai, extra_dir / "generated", qcfg)
    materials_all = []
    gidx = SL.GlobalIndex({s: [f for f in v[1] if f.size <= SL.KV_MAX] for s, v in slide_pre.items()})
    # 選択肢ごとの参考スライドは、資料が少し増えただけで全部を調べ直さない:
    # 前回の結果を使い、増えたページだけを調べて、より近いページがあれば差し替える
    _keys = gidx.doc_keys()
    _prev_keys = set(memo_old.get(("gidx_keys",), ()))
    memo_new[("gidx_keys",)] = _keys
    _new_dis = [i for i, k_ in enumerate(_keys) if k_ not in _prev_keys]
    _here = {(d[1], d[2]) for d in gidx.docs}
    _full = not _prev_keys or len(_new_dis) > 0.3 * max(1, len(_keys))   # 大きく変わったときは全部やり直す
    _new_post = gidx.sub_post(_new_dis) if (_new_dis and not _full) else {}
    if _prev_keys and not _full and _new_dis:
        print(f"  スライド索引: 前回から増えた・変わったページ {len(_new_dis)}（全 {len(_keys)}）→ 選択肢の参考スライドはその分だけ調べ直し")

    def _wscore(h, subject):
        return h[2] * (1.2 if h[0] in _subj_files.get(subject, ()) else 1) if h else 0

    _subj_files = {}
    for _d in gidx.docs:
        _subj_files.setdefault(_d[0], set()).add(_d[1])

    def opt_hit(subject, txt):
        key = ("o2", subject, sha(txt, n=20))
        if key in memo_new:
            return memo_new[key]
        if key in memo_old and not _full:
            h = memo_old[key]
            if h is None or (h[0], h[1]) in _here:      # 前回のページがまだある
                if _new_post:
                    n_ = (gidx.search(txt, subject, post=_new_post) or [None])[0]
                    if n_ and _wscore(n_, subject) > _wscore(h, subject):
                        h = n_
                memo_new[key] = h
                return h
        h = (gidx.search(txt, subject) or [None])[0]
        memo_new[key] = h
        return h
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

    def expand_splits(qs):
        """サイトで分割された問題を「元のID~1, ~2…」に置き換える（分けた後の各問題への修正版も当てる）"""
        out = []
        for q in qs:
            ov = overrides.get(q.id)
            d = (ov or {}).get("data") or {}
            d = json.loads(d) if isinstance(d, str) else d
            if not (isinstance(d.get("parts"), list) and d["parts"] and apply_override(q, ov)):
                out.append(q)
                continue
            n = len(d["parts"])
            for i, p in enumerate(d["parts"]):
                k = copy.deepcopy(q)
                k.__dict__.pop("_parts", None)
                k.id, k.label = f"{q.id}~{i + 1}", f"{q.label}（{i + 1}/{n}）"
                k._imgs = []
                apply_override(k, {"data": {**p, "images": p.get("images", [])}})
                k._split_done = True
                if k.id in overrides:
                    apply_override(k, overrides[k.id])
                out.append(k)
        return out

    def refine(qs, subject, where):
        """修正版の適用 → 失敗したものだけAI補修 → 出題できないものを除く"""
        if remote.enabled and not args.no_remote and open_by_qid:
            fix_reported(qs)
        applied = []
        n0 = len(qs)
        qs = expand_splits(qs)
        nsp = sum(1 for q in qs if getattr(q, "_split_done", False))
        if nsp:
            report_lines.append(f"[{subject}] サイトでの分割を適用: {nsp - (len(qs) - n0)} 問 → {nsp} 問{where}")
        for q in qs:
            if q.id in overrides and not getattr(q, "_split_done", False):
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
    uploaded_all: set = set()
    planned: dict = {}                    # 表示する資料（ファイル ID → [ファイル, 資料群]）。置き方は最後にまとめて決める
    need_pages: dict = defaultdict(set)   # 抜粋 PDF に入れるページ（問題の関連ページ・📌）

    def ensure_uploaded(files, subject="", gk=RS.SLIDES):
        """表示する資料として登録する → 表示できる ID。実際に送るのは最後（finalize_storage）"""
        ok = set()
        if not (remote.enabled and not args.no_remote):
            return ok
        for f in files:
            if f.pdf:
                planned.setdefault(f.id, [f, gk, subject])
                ok.add(f.id)
        return ok

    def note_pages(lst):
        for fid, pg, *_x in lst or []:
            if isinstance(fid, str):
                need_pages[fid].add(int(pg))

    def finalize_storage():
        """資料ごとに置き方を決めて送る → {ファイル ID: {"st": 置き方, "v": 表示用の ID, "x": 入っているページ, "src": 元ファイル}}
        kv: 全体を KV ／ r2: 全体を R2（合計 R2_MAX_GB まで）／ pages: 必要なページだけ（ほかは白紙）／ link: 置かない"""
        views = {}
        if not (remote.enabled and not args.no_remote) or not planned:
            return views
        MB = 1048576
        info = remote.r2_info()
        r2_on = bool(info.get("enabled"))
        # R2 があるときは、資料はすべて R2 へ（KV は書き込み 1,000 回/日・1GB と小さいので空けておく）。RESOURCE_KV_MB で KV に残す大きさを決められる
        kv_auto = int(float(os.environ.get("RESOURCE_KV_MB", "0" if r2_on else "15")) * MB)
        r2_left = int(os.environ.get("RESOURCE_R2_PER_RUN", "300"))   # 1回の publish で R2 に送る数（多いと時間がかかる）
        # 置けなかった資料（壊れている・形式が違う等）は、取り直しを指定するまで試さない
        upf_p = cache_dir / "upload_failed.json"
        try:
            upfail = json.loads(upf_p.read_text("utf-8"))
        except (OSError, ValueError):
            upfail = {}
        refetch_pats = [x for x in (os.environ.get("REFETCH_PATS", "") or "").split(";") if x.strip()]
        n_upskip = 0
        kv_budget = int(float(os.environ.get("RESOURCE_KV_GB", "0.8")) * 1073741824)   # 全体を KV に置く資料の合計の上限
        kv_whole = 0
        pad = int(os.environ.get("RESOURCE_PAGE_PAD", "1"))
        gmap = {g.key: g for g in groups_}
        r2_have = {x["id"]: x["size"] for x in info.get("items", [])} if r2_on else {}
        r2_max = int(info.get("max") or 0)
        tbl_ids = {sha(fid_, "tbl", n=24) for fid_, (f_, *_x) in planned.items() if f_.path.suffix.lower() in RS.TABLE_EXT}
        for rid in [i for i in r2_have if i not in planned and i not in tbl_ids]:   # 使わなくなった R2 の資料は先に消す（上限の空きを作る）
            try:
                remote.del_r2(rid)
                r2_have.pop(rid)
            except Exception:  # noqa: BLE001
                pass
        r2_used = sum(r2_have.values())
        have = pdf_list()
        # KV の書き込みは無料プランだと1日 1,000 回まで。1回の publish で使う回数に上限を設け、残りは次回に回す
        pend_p = cache_dir / "pdfs_pending.json"
        try:
            pend = json.loads(pend_p.read_text("utf-8"))
        except (OSError, ValueError):
            pend = {"add": [], "del": []}
        if pend["add"] or pend["del"]:      # 前回、一覧の更新だけ失敗していた分
            try:
                remote.pdfs_update(pend["add"], pend["del"])
                pend = {"add": [], "del": []}
            except Exception:  # noqa: BLE001
                pass
        have |= set(pend["add"])
        have -= set(pend["del"])
        gate = {"left": int(os.environ.get("RESOURCE_KV_WRITES", "300")), "fails": 0, "stop": "", "deferred": 0}
        added, removed = [], []

        class _Later(Exception):
            pass

        def kv_put(pid, data, label=""):
            n = remote.pdf_parts(len(data))
            if gate["stop"] or n > gate["left"]:
                gate["stop"] = gate["stop"] or "budget"
                raise _Later()
            if label:
                print(label)
            try:
                remote.put_pdf(pid, data, nolist=True)
            except KVQuota:
                gate["stop"] = "quota"
                raise _Later()
            except Exception:
                gate["fails"] += 1
                if gate["fails"] >= 3:
                    gate["stop"] = "fails"
                raise
            gate["left"] -= n
            gate["fails"] = 0
            have.add(pid)
            added.append(pid)

        def kv_del(pid):
            if gate["stop"] == "quota":
                return
            try:
                remote.del_pdf(pid, nolist=True)
                have.discard(pid)
                removed.append(pid)
            except KVQuota:
                gate["stop"] = "quota"
            except Exception:  # noqa: BLE001
                pass
        for f_, pg in remote.pin_pages():
            need_pages[f_].add(pg)
        ex_p = cache_dir / "excerpts.json"
        try:
            ex_old = json.loads(ex_p.read_text("utf-8"))
        except (OSError, ValueError):
            ex_old = {}
        ex_new, ex_rng, r2_keep, n_st = {}, {}, set(), defaultdict(int)
        store_rows = []
        r2_later = [0]
        kv_bytes = 0
        warned = set()
        # R2 に置いてあるものを先に（上限の計算で、置き済みのものが押し出されないように）
        # 順番: R2 に置き済み → 科目が決まっている資料 → 科目が決まっていない資料（それぞれ小さい順）
        for fid, (f, gk, subject) in sorted(planned.items(), key=lambda kv: (kv[0] not in r2_have, kv[1][2] in ("", "資料"),
                                                                             kv[1][0].pdf.stat().st_size)):
            g = gmap.get(gk)
            mode = g.store if g else "auto"
            sz = f.pdf.stat().st_size
            if fid in upfail:
                if any(x in f.full or x in f.rel for x in refetch_pats):
                    upfail.pop(fid)
                else:
                    n_upskip += 1
                    continue
            src = RS.src_url(g, f.full) if g and gk != RS.SLIDES or (g and g.open_tmpl) else ""
            if mode in ("auto", "r2") and fid in r2_have:
                st = "r2"
            elif mode == "link":
                st = "link" if src else "pages"
            elif mode == "kv":
                st = "kv" if sz <= SL.KV_MAX else "pages"
            elif mode == "pages":
                st = "pages"
            elif mode == "auto" and sz <= kv_auto and kv_whole + sz <= kv_budget:
                st = "kv"
            elif r2_on and r2_used + sz <= r2_max and (r2_left > 0 or fid not in have):
                st, r2_used = "r2", r2_used + sz
            elif sz <= SL.KV_MAX and kv_whole + sz <= kv_budget:
                st = "kv"          # 余裕があるうちは、大きな資料も全ページ取り込む（小さい順に詰める）
            else:
                if gk not in warned:
                    warned.add(gk)
                    why = ("1ファイルが大きすぎる（SLIDE_MAX_MB）" if sz > SL.KV_MAX else
                           f"Worker に置く資料の合計が上限（{kv_budget / 1073741824:.2f}GB）に達した" + ("ので R2 も上限" if r2_on else ""))
                    report_lines.append(f"[{subject or '資料'}] {f.rel} ほか: {why}ため、必要なページだけ置きます"
                                        + ("" if r2_on else "（R2 を使うと、大きな資料も全ページ置けます）"))
                st = "pages"
            if st == "kv":
                kv_whole += sz
            for _try in (1, 2):
                v = {"st": st, **({"src": src} if src else {})}
                try:
                    if st == "kv":
                        if fid not in have:
                            kv_put(fid, f.pdf.read_bytes(), f"  資料を送信: {f.rel}（{sz // 1024}KB{'・分割して送信' if sz > 24 * MB else ''}）")
                        kv_bytes += sz
                    elif st == "r2":
                        if fid not in r2_have:
                            if r2_left <= 0:
                                r2_later[0] += 1
                                raise _Later()
                            print(f"  資料を R2 に送信: {f.rel}（{sz / MB:.1f}MB）")
                            remote.put_r2(fid, f.pdf)
                            r2_left -= 1
                        r2_keep.add(fid)
                        if fid in have:        # KV に置いていた分は消す（KV の 1GB を空ける）
                            kv_del(fid)
                    elif st == "pages":
                        n = len(f.pages)
                        if not n:          # 文字が取れなかった PDF（パスワード付き・画像だけなど）はページ数を直接数える
                            try:
                                import fitz
                                with fitz.open(f.pdf) as _d:
                                    n = len(_d)
                            except Exception:  # noqa: BLE001
                                n = 1
                        pages = {1, 2}
                        for pg in need_pages.get(fid, ()):
                            pages.update(range(pg - pad, pg + pad + 1))
                        pages = {x for x in pages if 1 <= x <= n}
                        rng = RS.page_ranges(pages)
                        vid = sha(fid, json.dumps(rng), n=24)
                        if vid not in have:
                            if gate["stop"] and ex_old.get(fid) in have:   # 今回は送れない → 前回の抜粋のまま
                                vid = ex_old[fid]
                                rng = json.loads((cache_dir / "excerpts_rng.json").read_text("utf-8")).get(fid, rng) \
                                    if (cache_dir / "excerpts_rng.json").exists() else rng
                            else:
                                out = RS.make_excerpt(f.pdf, pages, cache_dir / "excerpt" / f"{vid}.pdf")
                                try:
                                    kv_put(vid, out.read_bytes(), f"  資料の抜粋を送信: {f.rel}（{len(pages)}/{n} ページ・{out.stat().st_size // 1024}KB）")
                                finally:
                                    out.unlink(missing_ok=True)
                        ex_rng[fid] = rng
                        kv_bytes += sz * len(pages) // max(n, 1)
                        ex_new[fid] = vid
                        v.update({"v": vid, "x": rng})
                    if fid in have and st in ("pages", "link"):   # 全体を置いていたものは消す
                        kv_del(fid)
                except _Later:
                    gate["deferred"] += 1
                    v = None
                except Exception as e:  # noqa: BLE001
                    report_lines.append(f"[{subject or '資料'}] {f.rel} を置けませんでした（{st}）: {e}"
                                        + ("→ 必要なページだけ置きます" if st == "r2" and _try == 1 else
                                           "（サイトの設定画面で「取り直す」を指定するまで、次からは試しません）"))
                    if st == "r2" and _try == 1:
                        r2_used -= sz
                        st = "pages"
                        continue
                    upfail[fid] = {"rel": f.full, "err": str(e)[:200], "at": int(time.time())}
                    v = None
                break
            if v is None:
                continue
            if st in ("kv", "r2", "pages") and f.path.suffix.lower() in RS.TABLE_EXT:   # Excel・CSV は表として見せる
                tid = sha(fid, "tbl", n=24)
                try:
                    tp = cache_dir / "tables" / f"{tid}.json.gz"
                    if not tp.exists():
                        tp.parent.mkdir(parents=True, exist_ok=True)
                        tp.write_bytes(gzip.compress(json.dumps(RS.make_table(f.path), ensure_ascii=False,
                                                                separators=(",", ":")).encode("utf-8")))
                    if st == "r2":
                        if tid not in r2_have:
                            remote.put_r2(tid, tp)
                        r2_keep.add(tid)
                    elif tid not in have:
                        kv_put(tid, tp.read_bytes(), f"  表を送信: {f.rel}（{tp.stat().st_size // 1024}KB）")
                    v["tb"] = tid
                except _Later:
                    pass
                except Exception as e:  # noqa: BLE001
                    report_lines.append(f"[{subject or '資料'}] {f.rel} を表として読めませんでした（PDF で表示します）: {e}")
            views[fid] = v
            uploaded_all.add(fid)
            n_st[st] += 1
            store_rows.append((st, sz, gmap[gk].name if gk in gmap else gk, subject, f.full))
        n_wait_del = 0
        for wid in wait_ids:                      # 科目が決まっていない資料は、置いてあれば消す（容量を空ける）
            if wid in have:
                kv_del(wid)
                n_wait_del += wid not in have
            if ex_old.get(wid) in have:
                kv_del(ex_old.pop(wid))
        if n_wait_del:
            print(f"  科目が決まっていない資料 {n_wait_del} 個を Worker から外しました（サイトの「資料の割当」で科目を決めると、次の publish で取り込みます）")
        for fid, vid in ex_old.items():          # 古い抜粋を消す
            if fid in ex_new and ex_new[fid] != vid and vid in have:
                kv_del(vid)
            elif fid not in ex_new and fid not in planned and vid in have:
                kv_del(vid)
            elif fid not in ex_new:
                ex_new[fid] = vid                  # 今回送れなかった分は、前回の抜粋を覚えておく
        ex_p.write_text(json.dumps(ex_new), "utf-8")
        try:
            old_rng = json.loads((cache_dir / "excerpts_rng.json").read_text("utf-8"))
        except (OSError, ValueError):
            old_rng = {}
        (cache_dir / "excerpts_rng.json").write_text(json.dumps({**old_rng, **ex_rng}), "utf-8")
        pend = {"add": sorted(set(pend["add"]) | set(added)), "del": sorted(set(pend["del"]) | set(removed))}
        try:
            remote.pdfs_update(pend["add"], pend["del"])
            pend = {"add": [], "del": []}
        except Exception as e:  # noqa: BLE001
            print(f"  ※ 資料の一覧を更新できませんでした（次回の publish でやり直します）: {e}")
        pend_p.write_text(json.dumps(pend), "utf-8")
        if gate["stop"]:
            why = {"quota": "Cloudflare の KV の1日の書き込み上限（無料プランは 1,000 回。日本時間の朝9時に戻ります）に達したため",
                   "budget": f"1回の publish で送る上限（RESOURCE_KV_WRITES={os.environ.get('RESOURCE_KV_WRITES', '300')} 回）に達したため",
                   "fails": "送信の失敗が続いたため"}[gate["stop"]]
            msg = f"  ※ {why}、資料 {gate['deferred']} 個は今回送らず、次回の publish で送ります（それまではサイトに出ません）"
            print(msg)
            report_lines.append(msg.strip())
        for rid in set(r2_have) - r2_keep:   # R2 から別の置き方に変えたもの
            try:
                remote.del_r2(rid)
            except Exception:  # noqa: BLE001
                pass
        upf_p.write_text(json.dumps(upfail, ensure_ascii=False), "utf-8")
        if n_upskip:
            print(f"  前に置けなかった資料 {n_upskip} 個は飛ばしました（サイトの設定画面の「取り直す」で、もう一度試せます）")
        # どの資料をどこに置いたかの一覧（./publish.sh --storage で見られる）
        with open(cache_dir / "storage.tsv", "w", encoding="utf-8") as fo:
            fo.write("置き場所\tMB\t資料群\t科目\tファイル\n")
            for st_, sz_, gn_, sub_, path_ in sorted(store_rows, key=lambda r: (r[0], -r[1])):
                fo.write(f"{st_}\t{sz_ / MB:.2f}\t{gn_}\t{sub_}\t{path_}\n")
            for wid in sorted(wait_ids):
                fo.write(f"wait\t\t\t\t{wid}\n")
            for fid_, v_ in upfail.items():
                fo.write(f"failed\t\t\t\t{v_.get('rel', fid_)}（{v_.get('err', '')}）\n")
        if r2_later[0]:
            print(f"  R2 に送る資料のうち {r2_later[0]} 個は、次回の publish で送ります（1回 RESOURCE_R2_PER_RUN={os.environ.get('RESOURCE_R2_PER_RUN', '300')} 個まで）")
        if not r2_on:
            print("  R2: 使っていません（.env に R2_BUCKET を書くと、大きな資料・多くの資料を R2 に置けます）")
        names = {"kv": "Worker", "r2": "R2", "pages": "抜粋", "link": "リンクのみ"}
        print("  資料の置き場所: " + "・".join(f"{names[k]} {v_}" for k, v_ in n_st.items() if v_)
              + (f"（R2 {r2_used / 1073741824:.2f}/{r2_max / 1073741824:.2f}GB）" if r2_on else "")
              + f"（KV の資料 約{kv_bytes / 1073741824:.2f}GB／上限 RESOURCE_KV_GB={kv_budget / 1073741824:.2f}GB）"
              + (f"（科目未定で置いていないもの {len(wait_ids)} 個）" if wait_ids else ""))
        if n_st.get("pages") and not warned:
            report_lines.append("一部の資料は、必要なページだけ置いています（保存=pages の指定）。全ページ置くなら 保存=auto か kv にしてください")
        return views

    _pdfs: list = []

    def pdf_list():
        if not _pdfs:
            _pdfs.append(remote.list_pdfs())      # Worker に置いてある PDF の一覧は最初の1回だけ取る
        return _pdfs[0]

    # 前回の目次（科目が作れなかったとき、その科目は前回のデータのまま公開するため）
    prev_index, failed_subjects = {}, []
    try:
        _pm = json.loads((out / "meta.json").read_text("utf-8"))
        if _pm.get("salt") == b64(salt):
            prev_index = unseal(key, _pm["index"])
    except Exception:  # noqa: BLE001
        pass
    for subject in subjects:
        try:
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
                uploaded = ensure_uploaded(viewable, subject)
                shown = [f for f in viewable if f.id in uploaded or args.no_remote]
                slide_meta = [{"id": f.id, "name": f.rel, "lec": f.lec, "pages": len(f.pages),
                               **({"ref": 1} if f.rel.startswith("追加データ") or f.path.suffix.lower() in SL.DOCS else {})} for f in shown]
                _ids = {id(g) for g in slides_only}
                sl_shown = [f for f in shown if id(f) in _ids]   # 代表の関連ページは講義スライドから（参考資料は選択肢ごと・メモで使う）
                _t = time.time()
                msig = sha(subject, json.dumps(sorted([f.id, f.lec or ""] for f in sl_shown)), n=16)
                for q in kept:
                    d_ = q.public()

                    def calc(d_=d_):
                        # ファイルは ID で持つ（サイトで科目を付け替えても、どのファイルのどのページかは変わらない）
                        return [[sl_shown[fi].id, p_, s_] for fi, p_, s_ in SL.match_question(d_, sl_shown, tf)]
                    m = memo(("m2", msig, sha(SL.question_text(d_), d_.get("unit") or "", n=20)), calc)
                    ref = getattr(q, "_slref", None)      # ノートの「対応スライド」列（ファイル名＋ページ）は先頭に置く
                    if ref:
                        man = []
                        for nm, pg_ in ref:
                            f_ = _find_slide(shown, nm)
                            if f_ and 1 <= pg_ <= max(1, len(f_.pages)) and [f_.id, pg_] not in [x[:2] for x in man]:
                                man.append([f_.id, pg_, 1.0])
                        if man:
                            m = man + [x for x in (m or []) if x[:2] not in [y[:2] for y in man]]
                    if m:
                        slide_match[q.id] = m
                        note_pages(m)
                spent[(subject, "問題ごとの関連スライドページ")] += time.time() - _t
            # ほかの資料群（家のサーバーなど）：この科目に割り当たった資料の中から、問題ごとの関連ページ
            res_match: dict = defaultdict(dict)
            for g in groups_[1:]:
                gfs = [f for f in res_pre[g.key].get(subject, []) if f.pdf]
                if not gfs:
                    continue
                _t = time.time()
                up = ensure_uploaded(gfs, subject, g.key)
                gfs = [f for f in gfs if f.id in up or args.no_remote]
                if gfs:
                    gtf = SL.index_pages(gfs)
                    gsig = sha(g.key, json.dumps(sorted(f.id for f in gfs)), n=16)
                    for q in kept:
                        d_ = q.public()

                        def calc(d_=d_):
                            return [[gfs[fi].id, p_, s_] for fi, p_, s_ in SL.match_question(dict(d_, unit=""), gfs, gtf)]
                        m = memo(("r", gsig, sha(SL.question_text(d_), n=20)), calc)
                        if m:
                            res_match[q.id][g.key] = m
                            note_pages(m)
                spent[(subject, f"資料群「{g.name}」の関連ページ")] += time.time() - _t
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
                if res_match.get(q.id):
                    d["rs"] = res_match[q.id]
                # 選択肢ごとの参考スライド（全科目から一番近いページ。サイトで変更可）
                os_ = {}
                for oid, txt in SL.option_texts(d).items():
                    hit = opt_hit(subject, txt)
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
            # GitHub は 100MB を超えるファイルを受け付けないので、大きい科目は約 40MB ごとに分ける
            sizes = [len(json.dumps(d, ensure_ascii=False).encode()) for d in pub]
            chunks, cur, tot = [], [], 0
            for d, n in zip(pub, sizes):
                if cur and tot + n > SPLIT_BYTES:
                    chunks.append(cur); cur, tot = [], 0
                cur.append(d); tot += n
            chunks.append(cur)
            stem = f"s_{sha(subject, n=12)}"
            more, wh = [], set()
            for i in range(1, len(chunks)):
                f_, w_ = write_bundle(f"{stem}.{i}", {"subject": subject, "questions": chunks[i]})
                more.append(f_); wh.add(w_)
            main_b = {**bundle, "questions": chunks[0]} | ({"more": more} if more else {})
            fname, w_ = write_bundle(stem, main_b)
            wh.add(w_)
            if wh == {"r2"}:   # 一部だけ R2 に置けなかったときは、まとめて GitHub 側へ
                pass
            elif "r2" in wh:
                more = [write_bundle_gh(f"{stem}.{i}", {"subject": subject, "questions": chunks[i]}) for i in range(1, len(chunks))]
                fname = write_bundle_gh(stem, {**bundle, "questions": chunks[0]} | ({"more": more} if more else {}))
                wh = {"gh"}
            if more:
                print(f"  データが大きいので {len(chunks)} 個のファイルに分けました")
            index["subjects"].append({"name": subject, "file": fname, "count": len(kept), "units": unit_list,
                                      "source": path.name if path else "サイトから追加"} | ({"r2": 1} if wh == {"r2"} else {}))
            if args.plain:
                pd = cache_dir / "plain"
                pd.mkdir(parents=True, exist_ok=True)
                (pd / f"{subject}.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=1), "utf-8")
            spent[(subject, "暗号化・書き出し")] += time.time() - _t

        except Exception as e:  # noqa: BLE001  1つの科目の不具合で全体を止めない
            import traceback
            tb = traceback.format_exc().strip().splitlines()
            index["subjects"] = [x for x in index["subjects"] if x.get("name") != subject]
            prev = next((x for x in prev_index.get("subjects", []) if x.get("name") == subject), None)
            stem = f"s_{sha(subject, n=12)}"
            if prev:
                index["subjects"].append(prev)
                for f_ in out.glob(stem + "*.json"):
                    files_written.add(f_.name)
                for k_, v_ in site_map.items():
                    if k_ == stem or k_.startswith(stem + "."):
                        site_used.add(v_[1]); site_new[k_] = v_
            msg = f"[{subject}] ※ 作れませんでした（{type(e).__name__}: {e}）" + ("→ 前回のデータのまま公開します" if prev else "→ この科目は今回は載りません")
            print("  " + msg); print("    " + (tb[-3] if len(tb) >= 3 else "").strip())
            report_lines.append(msg + " / " + " | ".join(t.strip() for t in tb[-4:]))
            failed_subjects.append(subject)
    if failed_subjects:
        print(f"※ 作れなかった科目: {'、'.join(failed_subjects)}（ほかの科目は公開します。詳しくは build_report.txt）")
    # 古いファイルを掃除（分割ファイル s_xxx.N.json も）
    for p in out.glob("s_*.json"):
        if p.name not in files_written:
            p.unlink()
    if site_have is not None:
        index["data"] = remote.url.rstrip("/") + "/data/"
        # R2 の古い科目データを消す。publish が重なったり push に失敗したりしても、公開中の目次が指すファイルを
        # 消さないよう、置いてから SITE_KEEP_DAYS 日（既定 3 日）たったものだけ消す
        keep = site_used | {v[1] for v in site_map.values()}
        old_ms = (time.time() - float(os.environ.get("SITE_KEEP_DAYS", "3")) * 86400) * 1000
        gone = [n for n, at in site_have.items() if n not in keep and at and at < old_ms]
        for n in gone:
            try:
                remote.del_site(n)
            except Exception:  # noqa: BLE001
                pass
        site_map_f.parent.mkdir(parents=True, exist_ok=True)
        site_map_f.write_text(json.dumps(site_new), "utf-8")
        n_r2 = sum(1 for x in index["subjects"] if x.get("r2"))
        print(f"科目データ: R2 に {n_r2}/{len(index['subjects'])} 科目（今回送ったファイル {site_sent}・消した古いファイル {len(gone)}）。GitHub には目次だけ")
    report_lines += qg.report
    for line in qg.report:
        print(line)
    if remote.enabled and not args.no_remote:
        try:
            send_once("cfg/materials", materials_all, lambda: remote.put_cfg_json("materials", materials_all))
            remote.put_cfg_json("qgen_built", int(time.time() * 1000))
        except Exception as e:  # noqa: BLE001
            print(f"※ 資料の一覧を送れませんでした: {e}")
    # 資料の一覧（サイトで科目を付け替える・資料群ボタンで開く）。科目の決まらない資料も表示できるよう置いておく
    catalog = {"groups": [{"key": g.key, "name": g.name} for g in groups_], "files": []}
    # 科目が決まっていない資料は Worker に置かない（一覧には出すので、サイトの「資料の割当」で科目を決めると次の publish で取り込む）
    wait_ids = set()
    for r in cat_files:
        if r[4] != "-" and r[1].pdf and r[1].id not in planned:
            if r[4] in subjects or os.environ.get("RESOURCE_UNASSIGNED") == "1":
                ensure_uploaded([r[1]], "資料", r[0])
            else:
                wait_ids.add(r[1].id)
    wait_ids -= set(planned)
    with step("資料", "資料の置き場所（KV・R2・抜粋）"):
        views = finalize_storage()
    seen_ids = set()
    for gk, f, a, why, eff in cat_files:
        if not f.pdf or (gk, f.id) in seen_ids or not (f.id in uploaded_all or f.id in wait_ids or args.no_remote):
            continue
        seen_ids.add((gk, f.id))
        catalog["files"].append({"id": f.id, "g": gk, "path": f.full, "name": f.rel, "pages": len(f.pages), "auto": a, "why": why,
                                 "lec": f.lec if eff == a else "", **({"ref": 1} if f.path.suffix.lower() in SL.DOCS else {}),
                                 **(views.get(f.id) or ({"st": "wait"} if f.id in wait_ids else {}))})
    print(f"  資料の一覧: {len(catalog['files'])} 個")
    # 文字検索用（スライド参照以外の資料群・科目の決まらない資料も探せるように）
    extra_rows: dict = defaultdict(list)
    in_gidx = {d[1] for d in gidx.docs}
    for gk, f, a, why, eff in cat_files:
        if (gk, f.id) in seen_ids and f.id not in in_gidx:
            bucket = eff if eff and eff != "-" and eff in subjects else "（未割当）"
            extra_rows[bucket] += [{"f": f.id, "p": i + 1, "t": re.sub(r"\s+", " ", t)[:4000]} for i, t in enumerate(f.pages) if t.strip()]
            in_gidx.add(f.id)
    if args.plain:
        (Path(args.cache) / "plain" / "_resfiles.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=1), "utf-8")
    # スライド内の文字検索（サイトで全科目を検索）用の文字と、読めなかった資料の一覧を Worker に置く
    if remote.enabled and not args.no_remote:
        try:
            send_once("cfg/resfiles", catalog, lambda: remote.put_cfg_json("resfiles", catalog))
            rows_by = gidx.texts_by_subject()
            for k, v in extra_rows.items():
                rows_by.setdefault(k, []).extend(v)
            st_add = st_del = 0
            for subj, rows in rows_by.items():
                def _put(subj=subj, rows=rows):
                    nonlocal st_add, st_del
                    a, d = remote.put_stext(subj, rows)
                    st_add += a; st_del += d
                try:
                    send_once(f"stext3/{subj}", rows, _put)
                except Exception as e:  # noqa: BLE001  D1 の上限など。次回また差分を送る
                    print(f"  ※ 全科目検索用の文字を送れませんでした（{subj}）: {str(e)[:160]}")
                    if "limit" in str(e).lower():
                        break
            if st_add or st_del:
                print(f"全科目検索用の文字: 入れ替え {st_add} まとまり・削除 {st_del}（D1）")
            gl = load_glossary(notes)
            if gl:
                try:
                    def _gput():
                        a, d = remote.put_gloss(gl)
                        if a or d:
                            print(f"単語帳: {len(gl)} 語（今回送った {a}・消した {d}）")
                    send_once("gloss1", gl, _gput)
                except Exception as e:  # noqa: BLE001
                    print(f"  ※ 単語帳を送れませんでした: {str(e)[:160]}")
            probs = [{"subject": s, "file": f, "why": why} for s, (fo, _) in slide_pre.items() for f, why in SL.PROBLEMS_BY.get(str(fo), [])]
            try:   # Worker に置けなかった資料も「取り直す」で指定できるように
                for v_ in json.loads((cache_dir / "upload_failed.json").read_text("utf-8")).values():
                    probs.append({"subject": "", "file": v_.get("rel", ""), "why": "サイトに置けませんでした: " + v_.get("err", "")[:120]})
            except (OSError, ValueError):
                pass
            send_once("slide_problems", probs, lambda: remote.put_cfg_json("slide_problems", probs))
        except Exception as e:  # noqa: BLE001
            print(f"※ スライドの検索用データを送れませんでした: {e}")
    if SL.PROBLEMS:
        print(f"※ 読めなかった資料 {len(SL.PROBLEMS)} 件（サイトの設定画面から「取り直す」を指定できます）:")
        for f, why in SL.PROBLEMS[:20]:
            print(f"   - {f}: {why}")
    meta = {"v": 1, "kdf": "PBKDF2-SHA256", "iter": ITER, "salt": b64(salt),
            "check": seal(key, {"ok": True}), "index": seal(key, index), "build": sha(str(time.time()), n=8),
            "title": os.environ.get("SITE_TITLE", "") or "医学クイズ", "site": os.environ.get("SITE_NAME", "main")}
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
    from ai_fix import NAMES as _AIN
    print(f"\nAI呼び出し {ai.calls} 回"
          + (f"（{'・'.join(f'{_AIN[k]} {v}' for k, v in ai.used.items())}）" if ai.used else "")
          + (f"［使えなかった: {'・'.join(f'{_AIN[k]}（{v}）' for k, v in ai.down.items())}］" if ai.down else "")
          + f"（キャッシュ利用 {ai.cache_hits} 件"
          + (f"、失敗続きのため見送り {nonlocal_skipped[0]} 件 → 再挑戦は ./publish.sh --retry-ai" if nonlocal_skipped[0] else "") + "）")
    n_drop = sum(1 for l in report_lines if " 除外 " in l)
    n_chk = sum(1 for l in report_lines if " 要確認 " in l)
    if open_reports:
        print(f"サイトからの不備報告 {len(open_reports)} 件（うち修正版あり {sum(1 for r in open_reports if r.get('qid') in overrides)} 件）")
    print(f"除外 {n_drop} 件・要確認 {n_chk} 件 → 詳細: {rp}")


if __name__ == "__main__":
    main()
