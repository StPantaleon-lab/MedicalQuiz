"""学習ノート（〔科目〕_学習ノート.xlsx）を読み、ルールベースで問題に変換して検証する。

AIは使わない。失敗・要修正のものには issues を付けて返し、ai_fix.py が後で補修する。
"""
from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path

import openpyxl

# ---------------------------------------------------------------------------
# 文字の正規化（長さを変えない：検出用コピーと表示用の位置を一致させる）
# ---------------------------------------------------------------------------
_FW = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}
_FW[0x3000] = 0x20  # 全角スペース


def det(s: str) -> str:
    """検出用：全角英数記号→半角（同じ長さ）。"""
    return s.translate(_FW)


def clean(s) -> str:
    if s is None:
        return ""
    s = str(s).replace("\r\n", "\n").replace("\r", "\n").replace("_x000D_", "")
    return s.strip()


def sha(*parts: str, n: int = 10) -> str:
    h = hashlib.sha1("␟".join(parts).encode("utf-8")).hexdigest()
    return h[:n]


# ---------------------------------------------------------------------------
# 選択肢ラベルの系列
# ---------------------------------------------------------------------------
CIRCLED = [chr(c) for c in range(0x2460, 0x2474)] + [chr(c) for c in range(0x3251, 0x3260)] + [chr(c) for c in range(0x32B1, 0x32C0)]
FAMILIES = {
    "latin": list("abcdefghijklmnopqrstuvwxyz"),
    "digit": [str(i) for i in range(1, 10)],
    "circled": CIRCLED,                       # ①〜㊿
    "kana": list("アイウエオカキクケコサシスセソ"),
    "roman": list("ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ"),               # AI補修メモより（Ⅰ〜Ⅹ の選択肢記号）
}
TF_OK = "○〇◯"
TF_NG = "×✗✕✖Xx"


def _label_class(fam: str) -> str:
    if fam == "latin":
        return "a-zA-J"
    return "".join(FAMILIES[fam])


def _norm_label(fam: str, s: str) -> str:
    return s.lower() if fam == "latin" else s


@dataclass
class Marker:
    start: int   # マーカー先頭
    end: int     # 本文開始位置
    label: str
    idx: int
    up: bool = False   # 元の記号が大文字（A〜J）


def find_markers(text: str, fam: str, loose: bool = False) -> list[Marker]:
    """選択肢・解説の行頭ラベルを探す。"""
    t = det(text)
    L = _label_class(fam)
    pats = []
    if fam == "circled":
        pats.append(rf"([{L}])[ \t.:、]*")
    else:
        # 「a.」「a)」「(a)」「a：」「a、」 — 直前は行頭か空白
        # 直前が「。」などでもよい（「…いる。1)介護 2)保健」— AI補修メモより。選択肢の検出だけ）
        pats.append(rf"(?:^|(?<=[\s]))[(]?([{L}])[).:、][ \t]*" if loose else rf"(?:^|(?<=[\s。．？?」:：）)]))[(]?([{L}])[).:、][ \t]*")
        # 行頭の「a 」
        pats.append(rf"(?m)^[ \t]*[(]?([{L}])[ \t]+")
        if fam == "latin":
            # 改行のない並び「a 心室中隔欠損症 b 心内膜床欠損症 …」「A 1年　B 2年　C 3年」（全角スペース区切り・大文字）
            pats.append(r"(?:^|(?<=[\s/、。]))([a-z])[ \t]+(?=\S)")
            if not loose:   # 以下は選択肢の検出だけ（解説では「mg/dL」の d などを誤認するため使わない）— AI補修メモより
                # 大文字は全角スペース区切りの並びだけ「A 1年　B 2年　C 3年」（「Gross A 型」と区別）
                pats.append(r"(?:^|(?<=[ \n]))([A-J])[ \t]+(?=\S)")   # 直前が全角スペースか行頭かは下で元の文字を見て確かめる
                # 記号の直後に本文「a結核 b麻疹 c梅毒 eB型肝炎」
                pats.append(r"(?:^|(?<=[\s、。]))([a-z])(?=[A-Z\u3040-\u30ff\u4e00-\u9fff])")
        if loose:
            # 解説用：「×a」「a ×」「a（×）」「a→」「／b 梅毒」
            pats.append(rf"(?:^|(?<=[\s。/]))[○×◯✕✗✓〇]\s*([{L}])(?![A-Za-z])[).:、]?[ \t]*")
            pats.append(rf"(?:^|(?<=[\s。/]))[(]?([{L}])[)]?\s*(?=[○×◯✕✗✓〇]|→|[(][○×◯✕✗✓〇])")
    found: dict[int, Marker] = {}
    labels = FAMILIES[fam]
    for p in pats:
        upper_only = p.startswith("(?:^|(?<=[ \\n]))([A-J])")
        for m in re.finditer(p, t):
            if upper_only and m.start() > 0 and text[m.start() - 1] not in "\u3000\n":
                continue
            lab = _norm_label(fam, m.group(1))
            if lab not in labels:
                continue
            s = m.start()
            if s in found:
                continue
            found[s] = Marker(s, m.end(), lab, labels.index(lab), m.group(1).isupper())
    out = sorted(found.values(), key=lambda m: m.start)
    if fam == "latin" and not loose:
        # 小文字の「a.」「b.」で並んでいるときは、本文中の大文字（「Child-Pugh A）」など）を記号とみなさない — AI補修メモ 2026-12-20
        low = {m.label for m in out if not m.up}
        if {"a", "b"} <= low:
            out = [m for m in out if not m.up]
    # 同じ位置付近の重複除去
    dedup: list[Marker] = []
    for m in out:
        if dedup and m.start < dedup[-1].end:
            continue
        dedup.append(m)
    return dedup


def label_runs(markers: list[Marker]) -> list[list[Marker]]:
    """先頭ラベル（a/1/①/ア）から連番で続く並びをすべて返す。"""
    runs, cur = [], []
    for m in markers:
        if m.idx == 0:
            if len(cur) >= 2:
                runs.append(cur)
            cur = [m]
        elif cur and m.idx == cur[-1].idx + 1:
            cur.append(m)
    if len(cur) >= 2:
        runs.append(cur)
    return runs


# ---------------------------------------------------------------------------
# 解答の読み取り
# ---------------------------------------------------------------------------
_SEP = r"(?:\s*(?:,|、|・|と|/|&|および|及び|\s)\s*)"


def parse_answer(ans: str, fam: str) -> list[str]:
    t = det(ans)
    L = _label_class(fam)
    # 「(5)」「(b)(c)(d)」のように記号だけを括弧で囲んだ解答 — AI補修メモより
    t = re.sub(r"^\s*【\s*(正解|正答|解答)\s*】", r"\1 ", t)   # 「【正解】d」
    # 「＜答え: 1, 2＞」— 山括弧で囲んだ解答（AI補修メモ 2026-12-14）
    t = re.sub(r"^\s*[<＜〈《]\s*((?:正解|正答|解答|答え|答)[^>＞〉》\n]*?)\s*[>＞〉》]", r"\1", t)
    m0 = re.match(rf"^\s*(?:正解|正答|解答|答え|答)?[\s:=は]*((?:\(\s*[{L}]\s*\)\s*[、,・]?\s*)+)(?:$|\n|\s)", t)
    if m0:
        out = []
        for x in re.findall(rf"\(\s*([{L}])\s*\)", m0.group(1)):
            x = _norm_label(fam, x)
            if x not in out:
                out.append(x)
        return out
    # 「1）医師、4）はり師・きゅう師」のように「記号）本文」を「、」で並べた解答 — AI補修メモより
    pairs = re.findall(rf"(?:^|[、,，/／]\s*)([{L}])\s*[)）]\s*[^、,，/／\n]+", t.split("\n")[0].strip())
    if len(pairs) >= 2 and re.match(rf"^\s*[{L}]\s*[)）]", t):
        out = []
        for x in pairs:
            x = _norm_label(fam, x)
            if x not in out:
                out.append(x)
        return out
    t = re.sub(r"[(（][^)）]*[)）]", " ", t)        # 括弧内の注記を除く
    t = t.split("\n")[0]
    sep = f"(?:{_SEP})?" if fam == "circled" else _SEP     # 丸数字は「③⑤」のように続けて書くことがある
    m = re.match(rf"^[\s]*(?:正解|正答|解答|答え|答)?[\s:=は]*([{L}](?:{sep}[{L}])*)(?![A-Za-z0-9])", t)
    if not m:
        return []
    labs = re.findall(rf"[{L}]", m.group(1))
    out = []
    for x in labs:
        x = _norm_label(fam, x)
        if x not in out:
            out.append(x)
    return out


# ---------------------------------------------------------------------------
# 問題データ
# ---------------------------------------------------------------------------
@dataclass
class Option:
    id: str
    text: str
    expl: str = ""


@dataclass
class Question:
    id: str
    subject: str
    kind: str                 # past / original / disease / exam / lecture
    unit: str = ""
    topic: str = ""
    source: str = ""
    label: str = ""           # Claudeに結果を返すときの名前（問題IDや出典）
    stem: str = ""
    options: list = field(default_factory=list)   # list[Option]
    answer: list = field(default_factory=list)    # list[str]
    explanation: str = ""
    hint: str = ""
    note: str = ""
    flags: list = field(default_factory=list)
    seed: str = ""            # xlsx側の記録（ok / ng）
    issues: list = field(default_factory=list)    # 検証で見つかった問題（出力しない）
    raw: dict = field(default_factory=dict)       # AI補修用の元データ（出力しない）
    fixed_by: str = "rule"
    fmt: str = ""             # "written" = 選択肢のない記述・計算形式（国試の計算問題など）
    images: list = field(default_factory=list)    # [{"id","w","h","cap"}]（問題に付く画像）
    keys: list = field(default_factory=list)      # 試験の出典キー [[回・期, 問番号, 小問]]（重複判定・同じ回の問題一覧）
    ex: list = field(default_factory=list)        # ユーザーごとの解説 [{"by","at","e","o":{id:解説},"n","ans"}]
    aka: list = field(default_factory=list)       # 統合で消えた別ID（進捗の引き継ぎ用）
    by: str = ""              # 最初にこの問題を入れたユーザー

    def public(self) -> dict:
        d = asdict(self)
        d.pop("issues")
        for k in ("fmt", "images", "keys", "ex", "aka", "by"):
            if not d.get(k):
                d.pop(k, None)
        d["rh"] = raw_hash(self.raw)
        d["options"] = [o if isinstance(o, dict) else asdict(o) for o in self.options]
        return d


def raw_hash(raw: dict) -> str:
    import json as _j
    return sha(_j.dumps(raw, ensure_ascii=False, sort_keys=True), n=12)


FATAL = {"no_stem", "no_options", "few_options", "no_answer", "answer_not_in_options", "dup_options"}


def validate(q: Question) -> list[str]:
    """失敗判定。FATAL のものはAI補修しないと出題できない。"""
    issues = []
    if q.kind == "written" or q.fmt == "written":
        if not q.stem:
            issues.append("no_stem")
        if not q.explanation and not q.answer:
            issues.append("no_answer")
        return issues
    if len(q.stem) < 4:
        issues.append("no_stem")
    opts = q.options
    if not opts:
        issues.append("no_options")
    elif len(opts) < 2:
        issues.append("few_options")
    ids = [o.id if isinstance(o, Option) else o["id"] for o in opts]
    texts = [(o.text if isinstance(o, Option) else o["text"]).strip() for o in opts]
    if len(set(ids)) != len(ids):
        issues.append("dup_options")
    if any(not t for t in texts):
        issues.append("empty_option")
    if not q.answer:
        issues.append("no_answer")
    elif not set(q.answer) <= set(ids):
        issues.append("answer_not_in_options")
    # 次のラベルを飲み込んでいそうな選択肢（例："肝硬変 b. 胆石"）
    for t in texts:
        if len(t) > 300 or re.search(r"\s[b-e][.．)）]\s*\S", det(t)):
            issues.append("option_merged")
            break
    if opts and q.kind in ("past", "original") and "○×" not in q.flags:
        others = [o for o in opts if (o.id if isinstance(o, Option) else o["id"]) not in q.answer]
        expls = [(o.expl if isinstance(o, Option) else o.get("expl", "")) for o in others]
        n = sum(1 for e in expls if e.strip())
        if others and n == 0:
            issues.append("expl_missing")
        elif n < len(others):
            issues.append("expl_partial")
    return issues


def is_fatal(issues) -> bool:
    return any(i in FATAL for i in issues)


# ---------------------------------------------------------------------------
# 問題文＋選択肢の分解
# ---------------------------------------------------------------------------
def split_stem_options(text: str, answer_text: str = "") -> tuple[str, list[Option], list[str], str]:
    """問題文・選択肢セルを分解。解答に整合する系列を優先し、後ろにある並びを選ぶ。
    戻り値: stem, options, answer, family
    """
    best = None  # (score, stem, options, answer, fam)
    for fam in FAMILIES:
        ms = find_markers(text, fam)
        for run in label_runs(ms):
            opts = []
            for i, m in enumerate(run):
                end = run[i + 1].start if i + 1 < len(run) else len(text)
                opts.append(Option(m.label, text[m.end:end].strip().rstrip("、，,").strip()))
            # 最後の選択肢が後ろの文章（空行のあと）まで取り込まないようにする
            if opts and "\n\n" in opts[-1].text.strip():
                opts[-1].text = opts[-1].text.strip().split("\n\n")[0].strip()
            stem = text[:run[0].start].strip()
            ans = parse_answer(answer_text, fam) if answer_text else []
            consistent = bool(ans) and set(ans) <= {o.id for o in opts}
            score = (1 if consistent else 0, run[0].start, len(run))
            if best is None or score > best[0]:
                best = (score, stem, opts, ans if consistent else [], fam)
    if best is None:
        return text.strip(), [], [], ""
    _, stem, opts, ans, fam = best
    for o in opts:
        o.text = _clean_opt_text(o.text)
    # 「② ...」「④ ⑤ ⑥」のように中身のない選択肢は、正解でなければ除く — AI補修メモより
    kept = [o for o in opts if not _EMPTY_OPT.match(o.text) or o.id in ans]
    if len(kept) >= 2:
        opts = kept
    return stem, opts, ans, fam


_EMPTY_OPT = re.compile(r"^[\s.．…・‥]*$")


def _clean_opt_text(t: str) -> str:
    """選択肢の文末に残った「、」「。」や、対になっていない閉じ括弧を外す（「（管状腺腫）。」→「管状腺腫」）— AI補修メモより"""
    t = t.strip()
    for _ in range(3):
        t0 = t
        t = t.rstrip("、，,。．；; \t\u3000")
        if t.endswith(("）", ")")) and t.count("）") + t.count(")") > t.count("（") + t.count("("):
            t = t[:-1]
        if len(t) > 2 and t[0] in "（(" and t[-1] in "）)" and t[1:-1].count("（") + t[1:-1].count("(") == 0:
            t = t[1:-1]
        if t == t0:
            break
    return t.strip()


def _lis(ms):
    """ラベル番号が増えていく最長の並び（解説中の選択肢ラベルの拾い出し用）。"""
    n = len(ms)
    if not n:
        return []
    best = [1] * n
    prev = [-1] * n
    for i in range(n):
        for j in range(i):
            if ms[j].idx < ms[i].idx and best[j] + 1 > best[i]:
                best[i], prev[i] = best[j] + 1, j
    k = max(range(n), key=lambda i: (best[i], -i))
    out = []
    while k >= 0:
        out.append(ms[k]); k = prev[k]
    return out[::-1]


def _at_item_start(text, pos):
    """行頭・「／」「、」の直後など、列挙の先頭にあるか。"""
    before = text[:pos].rstrip(" \t　")
    return not before or before[-1] in "\n／/、，,。：:"


def split_explanation(expl: str, fam: str, option_ids: list[str]) -> tuple[str, dict[str, str]]:
    """解説を「全体」と「選択肢ごと」に分ける。
    「b クローン病、c 糖尿病、f Cushing症候群：いずれも器質的疾患」のようなまとめ書きは、
    共通のコメントをそれぞれに付ける。"""
    if not expl or not fam:
        return expl, {}
    # 先頭の「【正解 ②、④】」「正解 e（すべて）」は解答の見出し。選択肢の解説の開始とは見なさない — AI補修メモより
    hm = re.match(r"\s*(?:【\s*正(?:解|答)[^】\n]*】|正(?:解|答)[ \t:：]*[^\n]{0,30}?(?=\n|$))", expl)
    skip_to = hm.end() if hm else 0
    ms = [m for m in find_markers(expl, fam, loose=True) if m.label in option_ids and m.start >= skip_to]
    starts, seen = [], set()
    for m in ms:
        if _at_item_start(expl, m.start) and m.label not in seen:
            starts.append(m); seen.add(m.label)
    if len(starts) >= max(2, len(option_ids) // 3):
        chosen = starts          # 列挙の先頭にあるラベルは順不同でも採用
    else:
        chosen = _lis(ms)
    if len(chosen) < max(2, min(len(option_ids), 5) // 2):
        return expl, {}
    segs = []
    for i, m in enumerate(chosen):
        end = chosen[i + 1].start if i + 1 < len(chosen) else len(expl)
        segs.append((m, expl[m.end:end]))
    per = {}
    pending = []
    for m, seg in segs:
        body = seg.strip()
        same_line = "\n" not in seg.rstrip()
        if same_line and body and body[-1] in "、，,／/" and len(body) < 40:
            pending.append((m.label, body.rstrip("、，,／/ ")))
            continue
        per[m.label] = body
        if pending:
            first_line = body.split("\n")[0]
            comment = re.split(r"[：:]", first_line, 1)
            common = comment[1].strip() if len(comment) == 2 else ""
            for lab, name in pending:
                per[lab] = f"{name}：{common}" if common else name
            pending = []
    for lab, name in pending:
        per[lab] = name
    overall = expl[:chosen[0].start].strip()
    return overall, per


# ---------------------------------------------------------------------------
# シート・列の検出
# ---------------------------------------------------------------------------
SHEETS = {
    "past": (["問題解説"], {
        "source": ["出典"], "stem": ["問題文"], "answer": ["解答", "正解"], "expl": ["解説"],
        "note": ["確度", "備考"], "related": ["関連知識"], "drill": ["演習"], "unit": ["分配単元", "進捗単元"],
        "topic": ["分配論点", "進捗論点"], "lecref": ["対応講義"], "qno": ["問題番号"], "slref": ["対応スライド"],
    }, ["stem", "answer"]),
    "original": (["オリジナル"], {
        "qid": ["問題ID"], "unit": ["単元"], "sub": ["小項目"], "topic": ["論点"], "stem": ["問題文"],
        "choices": ["選択肢"], "answer": ["正解", "解答"], "expl": ["解説"], "note": ["確度", "備考"],
        "result": ["結果"],
    }, ["stem", "answer"]),
    "lecture": (["講義スライドまとめ", "講義まとめ"], {
        "no": ["No", "番号", "講義"], "field": ["分野"], "title": ["タイトル"], "content": ["内容"],
        "terms": ["略語", "重要語句"], "quote": ["引用", "解説"],
    }, ["title"]),
    "disease": (["見取り図"], {
        "cat": ["分類"], "name": ["疾患名"], "cause": ["病因", "機序", "関連症候群", "原因"], "symptom": ["症状", "所見"],
        "dx": ["検査・診断", "診断"], "tx": ["治療"], "lec": ["対応講義"],
    }, ["name"]),
    "exam": (["重要な検査", "検査の流れ"], {
        "cat": ["検査カテゴリ", "カテゴリ"], "name": ["検査名"], "purpose": ["目的", "原理"],
        "finding": ["所見", "ポイント"], "disease": ["関連疾患"], "lec": ["対応講義"],
    }, ["name"]),
}


GLOSS_SHEETS = ["用語集", "単語帳", "用語"]   # 指示書E のシート（名前に含まれていればよい）
GLOSS_COLS = {
    "term": ["用語", "見出し語", "単語"], "en": ["英語", "正式名称", "フルスペル", "English"],
    "kind": ["種類", "分類"], "aliases": ["別名", "同義語", "別表記"], "short": ["概説", "ひとこと", "要約"],
    "body": ["説明", "詳細"], "slref": ["対応スライド", "スライド"], "unit": ["単元", "講義"],
}


def load_glossary_sheet(path: Path, subject: str) -> list:
    """学習ノートの「用語集」シート → 単語帳の語 [{term, en, kind, aliases, short, body, tags}]"""
    try:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception:  # noqa: BLE001
        return []
    out = []
    try:
        for ws in wb.worksheets:
            if not any(n in ws.title for n in GLOSS_SHEETS):
                continue
            rows = list(ws.iter_rows(values_only=True))
            best = (0, None, {})
            for r, row in enumerate(rows[:6]):
                heads = [_hnorm(c) for c in row]
                cmap, used = {}, set()
                for key, al in GLOSS_COLS.items():
                    for j, h in enumerate(heads):
                        if j not in used and h and any(_hnorm(a) in h for a in al):
                            cmap[key] = j; used.add(j); break
                if len(cmap) > best[0]:
                    best = (len(cmap), r, cmap)
            _, hr, cmap = best
            if hr is None or "term" not in cmap:
                continue
            for row in rows[hr + 1:]:
                g = lambda k: clean(row[cmap[k]]) if k in cmap and cmap[k] < len(row) and row[cmap[k]] is not None else ""  # noqa: E731
                term = g("term")
                if not term:
                    continue
                body = g("body")
                if g("slref"):
                    body = (body + "\n\n" if body else "") + "【対応スライド】" + g("slref")
                out.append({"term": term, "en": g("en"), "kind": g("kind"),
                            "aliases": [x.strip() for x in re.split(r"[、,，/／\n]", g("aliases")) if x.strip()],
                            "short": g("short"), "body": body, "tags": [subject]})
    finally:
        wb.close()
    return out


def _hnorm(s) -> str:
    return re.sub(r"\s", "", det(clean(s)))


def find_sheet(wb, names):
    for ws in wb.worksheets:
        for n in names:
            if n in ws.title:
                return ws
    return None


def map_columns(ws, aliases: dict, required: list):
    """1〜6行目からヘッダー行を探して 列名→列番号 を返す。"""
    best = (0, None, {})
    for r in range(1, min(ws.max_row, 6) + 1):
        heads = [_hnorm(c.value) for c in ws[r]]
        cmap = {}
        used = set()
        for key, al in aliases.items():
            for j, h in enumerate(heads):
                if j in used or not h:
                    continue
                if any(a in h for a in al):
                    cmap[key] = j
                    used.add(j)
                    break
        if len(cmap) > best[0]:
            best = (len(cmap), r, cmap)
    _, hr, cmap = best
    ok = hr is not None and all(k in cmap for k in required)
    return hr, cmap, ok


def sheet_headers_and_samples(ws, n=3):
    rows = []
    for r in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 1 + n), values_only=True):
        rows.append([clean(v)[:80] for v in r])
    return rows


def iter_rows(ws, hr, cmap, with_rows=False):
    for n, r in enumerate(ws.iter_rows(min_row=hr + 1, values_only=True), start=hr + 1):
        row = {k: clean(r[j]) if j < len(r) else "" for k, j in cmap.items()}
        if any(row.values()):
            if with_rows:
                row["_r"] = [n]
            yield row


def sheet_images(ws) -> list[tuple[int, bytes]]:
    """シートに貼られた画像 [(行番号, 画像データ)]。"""
    out = []
    for img in getattr(ws, "_images", []) or []:
        try:
            r = img.anchor._from.row + 1
            data = img._data()
        except Exception:  # noqa: BLE001
            continue
        if data:
            out.append((r, data))
    return out


def images_by_row(ws, data_rows: list[int]) -> dict[int, list[bytes]]:
    """画像を「その位置以前で最も近いデータ行」に割り当てる（問題行の下の空き行に貼られた画像も拾う）。"""
    rows = sorted(set(data_rows))
    out: dict[int, list[bytes]] = {}
    for r, data in sheet_images(ws):
        cand = [x for x in rows if x <= r]
        if cand:
            out.setdefault(cand[-1], []).append(data)
    return out


# ---------------------------------------------------------------------------
# 単元の正規化
# ---------------------------------------------------------------------------
def norm_unit(s: str) -> str:
    t = det(s or "")
    m = re.search(r"L\s*(\d+)", t)
    if m:
        return f"L{int(m.group(1))}"
    m = re.match(r"^\s*(?:第)?(\d+)(?:回)?\s*$", t)
    if m:
        return f"L{int(m.group(1))}"
    if "未対応" in t:
        return "未対応"
    return ""


def subject_from_filename(p: Path) -> str:
    stem = p.stem
    stem = re.sub(r"\s*[\(（]\d+[\)）]$", "", stem)
    stem = re.sub(r"_?学習ノート.*$", "", stem)
    return stem.strip("_ ") or p.stem


# ---------------------------------------------------------------------------
# 変換本体
# ---------------------------------------------------------------------------
@dataclass
class Notebook:
    subject: str
    path: Path
    questions: list
    units: dict              # L12 -> タイトル
    lectures: list           # AI出題用の講義行
    sheet_problems: list     # (シート種別, 理由, ヘッダー見本)


def _seed_from(text: str) -> str:
    t = clean(text)
    if t in ("正", "済", "○", "〇"):
        return "ok"
    if t in ("誤", "要復習", "×"):
        return "ng"
    return ""


def load_notebook(path: Path, column_overrides: dict | None = None, subject: str | None = None) -> Notebook:
    """column_overrides: {kind: {key: col_index}}（AIによる列対応の結果）
    subject: 科目名（省略時はファイル名から）。各問題の q._imgs に、その行に貼られた画像データが入る。"""
    subject = subject or subject_from_filename(path)
    wb = openpyxl.load_workbook(path, data_only=True, read_only=False)
    qs: list[Question] = []
    units: dict[str, str] = {}
    lectures = []
    problems = []

    def get(kind):
        names, aliases, req = SHEETS[kind]
        ws = find_sheet(wb, names)
        if ws is None:
            return None, None, None
        hr, cmap, ok = map_columns(ws, aliases, req)
        ov = (column_overrides or {}).get(kind)
        if ov:
            hr = ov.get("_header_row", hr or 1)
            cmap = {k: v for k, v in ov.items() if not k.startswith("_")}
            ok = all(k in cmap for k in req)
        if not ok:
            problems.append((kind, ws.title, sheet_headers_and_samples(ws)))
            return None, None, None
        return ws, hr, cmap

    # 講義（単元名の辞書）
    ws, hr, cmap = get("lecture")
    if ws:
        for row in iter_rows(ws, hr, cmap):
            u = norm_unit(row.get("no", "")) or norm_unit(row.get("title", ""))
            if not u:
                continue
            units[u] = row.get("title", "")
            lectures.append({"unit": u, **row})

    # 過去問
    ws, hr, cmap = get("past")
    if ws:
        rows = list(merge_continuations(iter_rows(ws, hr, cmap, with_rows=True)))
        imgs = images_by_row(ws, [row["_r"][0] for row in rows])
        for i, row in enumerate(rows):
            rr = row.pop("_r", [])
            if not row.get("stem"):
                continue            # 見出し行（L1 新生児… など）
            pics = [d for r in rr for d in imgs.get(r, [])]
            for q in expand_past(subject, row):
                q._src = ("past", dict(row))
                q._imgs = pics
                qs.append(q)

    # オリジナル問題：名前に「オリジナル」を含むシートをすべて読む（update74）
    #   「問題ID」列がある → オリジナル問題の形式／ない → 問題解説と同じ形式（出典・問題番号・問題文・選択肢・正解・解説…）
    seen_ids = {q.id for q in qs}
    first = True
    for ws in [w for w in wb.worksheets if "オリジナル" in w.title]:
        names, aliases, req = SHEETS["original"]
        hr, cmap, ok = map_columns(ws, aliases, req)
        ov = (column_overrides or {}).get("original") if first else None
        if ov:
            hr = ov.get("_header_row", hr or 1)
            cmap = {k: v for k, v in ov.items() if not k.startswith("_")}
            ok = all(k in cmap for k in req)
        if ok and "qid" in cmap:
            first = False
            rows = list(iter_rows(ws, hr, cmap, with_rows=True))
            imgs = images_by_row(ws, [row["_r"][0] for row in rows])
            for i, row in enumerate(rows):
                rr = row.pop("_r", [])
                q = _original_question(subject, row, i)
                q._src = ("original", dict(row), i)
                q._imgs = [d for r in rr for d in imgs.get(r, [])]
                q.id = _uniq_id(q.id, seen_ids)
                qs.append(q)
            continue
        _, paliases, preq = SHEETS["past"]
        hr2, cmap2, ok2 = map_columns(ws, paliases, preq)
        if not ok2:
            if ok:          # 問題ID 列はないが、オリジナル形式では読める
                first = False
                rows = list(iter_rows(ws, hr, cmap, with_rows=True))
                imgs = images_by_row(ws, [row["_r"][0] for row in rows])
                for i, row in enumerate(rows):
                    rr = row.pop("_r", [])
                    q = _original_question(subject, row, i)
                    q._src = ("original", dict(row), i)
                    q._imgs = [d for r in rr for d in imgs.get(r, [])]
                    q.id = _uniq_id(q.id, seen_ids)
                    qs.append(q)
            else:
                problems.append(("original", ws.title, sheet_headers_and_samples(ws)))
            continue
        rows = list(merge_continuations(iter_rows(ws, hr2, cmap2, with_rows=True)))
        imgs = images_by_row(ws, [row["_r"][0] for row in rows])
        for i, row in enumerate(rows):
            rr = row.pop("_r", [])
            if not row.get("stem"):
                continue            # 見出し行（L1 新生児… など）
            pics = [d for r in rr for d in imgs.get(r, [])]
            qno = clean(row.get("qno", "")) or f"{ws.title}-{i + 1}"
            slref = _parse_slref(row.get("slref", ""))
            for q in expand_past(subject, row):
                suf = q.id.split("#", 1)[1] if "#" in q.id else ""
                q.id = _uniq_id(f"{subject}|O|{qno}" + (f"#{suf}" if suf else ""), seen_ids)
                if q.kind == "past":
                    q.kind = "original"
                q.source = qno
                q.label = qno if not suf else f"{qno}-{suf}"
                q._src = ("past", dict(row), i)
                q._imgs = pics
                q._slref = slref
                qs.append(q)

    # 疾患見取り図・検査の流れ（ルールで自動出題）
    ws, hr, cmap = get("disease")
    if ws:
        qs.extend(_disease_questions(subject, list(iter_rows(ws, hr, cmap))))
    ws, hr, cmap = get("exam")
    if ws:
        qs.extend(_exam_questions(subject, list(iter_rows(ws, hr, cmap))))

    for q in qs:
        if not q.issues:
            q.issues = validate(q)
    return Notebook(subject, path, qs, units, lectures, problems)


def _uniq_id(qid: str, seen: set) -> str:
    """シートをまたいで同じ ID になったら、後のほうに @2, @3… を付ける"""
    out, n = qid, 2
    while out in seen:
        out, n = f"{qid}@{n}", n + 1
    seen.add(out)
    return out


SLREF_RE = re.compile(r"([^\s「」【】/\\]+?\.(?:pdf|pptx?|docx?))\s*(?:[（(][^）)\n]{0,40}[）)]\s*)?(?:p\.?|P\.?|ページ|頁)\s*(\d+)", re.I)


def _parse_slref(text: str) -> list:
    """「【対応スライド】1_新生児・未熟児①.pdf p.7」→ [("1_新生児・未熟児①.pdf", 7)]"""
    out = []
    for m in SLREF_RE.finditer(det(text or "")):
        x = (m.group(1).strip(), int(m.group(2)))
        if x not in out:
            out.append(x)
    return out


def _related_unit(text: str) -> tuple[str, str]:
    m = re.search(r"L\s*(\d+)\s*(?:[（(]([^）)]*)[）)])?", det(text or ""))
    if not m:
        return "", ""
    return f"L{int(m.group(1))}", (m.group(2) or "")


_BOILER = re.compile(r"\n?解答用紙(?:なし|はない)[^\n]*")
CONT_RE = re.compile(r"^[（(]?続き[)）]?$")


def merge_continuations(rows):
    """「（続き）」行を直前の問題行に連結する（問題文・解説がセルをまたいでいる場合）。"""
    prev = None
    for row in rows:
        if CONT_RE.match(det(row.get("source", "")).strip()) and prev is not None:
            for k in ("stem", "answer", "expl", "note"):
                v = row.get(k, "")
                if v:
                    prev[k] = (prev.get(k, "") + "\n" + v).strip()
            if "_r" in row:
                prev["_r"] = prev.get("_r", []) + row["_r"]
            continue
        if prev is not None:
            yield prev
        prev = dict(row)
    if prev is not None:
        yield prev


def _row_meta(row):
    unit = norm_unit(row.get("unit", ""))
    topic = row.get("topic", "")
    if not unit:
        unit, t2 = _related_unit(row.get("related", ""))
        topic = topic or t2
    if not unit:
        unit = norm_unit(row.get("lecref", ""))
    if not topic:
        lr = row.get("lecref", "").split("\n")
        topic = lr[1] if len(lr) > 1 else ""
    return unit or "未分類", topic


def _flags(text, note):
    f = []
    if re.search(r"画像|写真|図|別冊|心電図|組織像", det(note)) or re.search(r"写真|画像|図を示す|別冊|を示す。|右側に示す", text):
        f.append("画像")
    if "確度中" in note or "確度低" in note or "要確認" in note:
        f.append("確度中")
    return f


def _new_past(subject, row, src, idkey, text, ans_text, expl, extra_raw=None, own_cells=False) -> Question:
    unit, topic = _row_meta(row)
    note = row.get("note", "")
    q = Question(
        id=f"{subject}|P|{idkey}", subject=subject, kind="past", unit=unit, topic=topic, source=src,
        label=f"過去問 {src}".strip(), note=note,
        raw={"問題文・選択肢": row.get("stem", ""), "解答": row.get("answer", ""), "解説": row.get("expl", ""),
             "確度・備考": note, **(extra_raw or {})},
        seed=_seed_from(row.get("drill", "")),
    )
    if own_cells:      # 類題などに分けた問題は、その問題の分だけを AI 補修に渡す
        q.raw = {"問題文・選択肢": text, "解答": ans_text, "解説": expl, "確度・備考": note, **(extra_raw or {})}
    q.flags = _flags(text, note)
    _fill_mcq(q, text, ans_text, expl)
    q.hint = _rule_hint(q)
    return q


WRITTEN_CUE = re.compile(r"記入し|答えなさい|答えよ|書きなさい|述べ(?:なさい|よ)|説明(?:しなさい|せよ)|記述(?:しなさい|せよ)|(?:カッコ|括弧|（\s*）|\(\s*\))内?を[^\n。．]{0,12}埋め(?:なさい|よ)")
CHOOSE_CUE = re.compile(r"選(?:び|べ|ん)|どれか|はどれ")


def _numbered_answer_lines(ans: str) -> bool:
    """解答が「1）ア 陽証・実証\n2）オ 桂枝茯苓丸」「1.気虚証\n2.補法」のように小問ごとの行に分かれている — AI補修メモより"""
    nums = [int(m.group(1)) for l in det(ans or "").split("\n")
            if (m := re.match(r"^\s*(\d{1,2})\s*[)）.．]\s*\S", l))]
    return len(nums) >= 2 and nums[:len(nums)] == list(range(1, len(nums) + 1))


def _paren_choices(text: str, ans_text: str):
    """文中の「（6割以上・7割以上・8割以上）」から選ぶ問題。解答がそのどれかと一致するときだけ — AI補修メモより"""
    a = re.sub(r"\s", "", det(re.sub(r"[(（][^)）]*[)）]", "", (ans_text or "").split("\n")[0])))
    if not a:
        return None
    for m in re.finditer(r"[（(]([^（）()\n]{2,80})[）)]", text):
        items = [x.strip() for x in re.split(r"[・／/]", m.group(1)) if x.strip()]
        if not 2 <= len(items) <= 6 or any(len(x) > 20 for x in items):
            continue
        hits = [i for i, x in enumerate(items) if re.sub(r"\s", "", det(x)) == a]
        if len(hits) == 1:
            opts = [Option(FAMILIES["latin"][i], x) for i, x in enumerate(items)]
            stem = text[:m.start()] + "（　　）" + text[m.end():]
            return stem.strip(), opts, [opts[hits[0]].id], "latin"
    return None


_LP_RE = re.compile(r"[（(]((?:\s*[a-jA-J1-9][:：][^、,，;；:：（）()\n]{1,30}[、,，;；]?){3,10})\s*[）)]")


def _labeled_paren_choices(text: str, ans_text: str):
    """文中の「(a:角層、b:顆粒層、c:有棘層、d:基底層、e:真皮下層)」から選ぶ問題（AI補修メモ 2026-12-14・皮膚科）。
    「〔2021:… ①… ②…〕」のような別年度の版は問題文から外して解説の末尾に回す。"""
    for m in _LP_RE.finditer(text):
        items = re.findall(r"([a-jA-J1-9])[:：]\s*([^、,，;；]+)", m.group(1))
        fam = "digit" if items[0][0].isdigit() else "latin"
        labs = [x.lower() for x, _ in items]
        if labs != FAMILIES[fam][:len(labs)]:
            continue
        opts = [Option(l, t.strip()) for l, (_, t) in zip(labs, items)]
        ans = [a for a in parse_answer(ans_text, fam) if a in labs] or _answer_by_text(ans_text, opts)
        if not ans:
            continue
        stem = text[:m.start()] + "（　　）" + text[m.end():]
        notes = re.findall(r"〔[^〕]*〕", stem)
        stem = re.sub(r"\s*〔[^〕]*〕", "", stem).strip()
        return stem, opts, ans, fam, "\n".join(notes)
    return None


def _answer_for_version(text: str, ans_text: str, fam: str, ids: list) -> list:
    """問題文が「（2022版）①… ②…」で、解答が「PPIとSSRI（2022:②⑤、2023:①⑤）」のように年度ごとに書かれている
    → 問題文の版の年度の正解を使う（AI補修メモ 2026-12-14・頭頸部）。"""
    m = re.search(r"[（(]\s*((?:19|20)\d\d)\s*年?版\s*[）)]", text or "")
    if not m:
        return []
    y = m.group(1)
    a = re.search(rf"{y}\s*年?\s*[:：]\s*([^、,，/／;；)）\n]+)", det(ans_text or ""))
    if not a:
        return []
    got = [x for x in parse_answer(a.group(1), fam) if x in ids]
    return got


def _answer_by_text(ans_text: str, opts) -> list:
    """解答が記号でなく選択肢の本文で書かれている（「腎臓」「就寝時にベッド柵で囲む（2021：d）」）— AI補修メモより"""
    a = det(ans_text or "").split("\n")[0]
    a = re.sub(r"[(（][^)）]*[)）]", "", a)
    a = re.sub(r"^\s*(?:正解|正答|解答|答え|答)[\s:：は]*", "", a).strip(" 　。．")
    if not a:
        return []
    na = re.sub(r"\s", "", a)
    hits = [o.id for o in opts if re.sub(r"\s|[(（][^)）]*[)）]", "", det(o.text)).strip("。．") == na]
    return hits if len(hits) == 1 else []


EXCERPT_RE = re.compile(r"【\s*選択肢\s*(?:[（(]\s*抜粋\s*[）)])?\s*】")
_CIRC = "\u2460-\u2473\u3251-\u325f\u32b1-\u32bf"
EXC_TOK = re.compile(rf"(?:^|\s)([{_CIRC}]|[a-zA-Z]\.)\s*(\S.*?)(?=\s+(?:[{_CIRC}]|[a-zA-Z]\.)|$)")


def _excerpt_choices(text, ans_main):
    """穴埋めの語群が「【選択肢(抜粋)】②大田原症候群 ③West症候群 …」「l.小脳 p.大脳 …」と本文の後ろに書かれている — AI補修メモより
    → 語群を選択肢にし、解答「大田原症候群(②)、West症候群(③)」の（）内の記号を正解にする。"""
    m = EXCERPT_RE.search(text)
    if not m:
        return None
    body = text[m.end():].strip()
    opts = [Option(t.group(1).rstrip(".").lower() if t.group(1)[0].isascii() else t.group(1), t.group(2).strip())
            for t in EXC_TOK.finditer(body)]
    ids = [o.id for o in opts]
    if len(opts) < 2 or len(set(ids)) != len(ids):
        return None
    ans = []
    for g in re.findall(r"[（(]\s*([^()（）\s]{1,3})\s*[）)]", ans_main):
        g = g.rstrip(".").lower() if g[0].isascii() else g
        if g in ids and g not in ans:
            ans.append(g)
    if not ans:
        ans = _answer_by_text(ans_main, opts)       # 「フロッピーインファント(floppy infant)」のように記号がなく語で書かれた解答
    if not ans:
        return None
    return text[:m.start()].strip(), opts, ans


def _expl_by_name(expl, opts):
    """解説が「大田原症候群(…)→ West症候群(…)→ …」と選択肢の名前で始まる節の並びのとき、節ごとに選択肢へ付ける。"""
    pos = []
    for o in opts:
        mm = re.search(re.escape(o.text) + r"\s*[（(：:]", expl)
        if mm:
            pos.append((mm.start(), o, mm.end()))
    if len(pos) < 2:
        return expl, {}
    pos.sort(key=lambda x: x[0])
    per = {}
    for i, (st, o, en) in enumerate(pos):
        end = pos[i + 1][0] if i + 1 < len(pos) else len(expl)
        per[o.id] = expl[st:end].strip(" →\n")
    return expl[:pos[0][0]].strip(), per


def _fill_mcq(q: Question, text, ans_text, expl):
    ans_main = _BOILER.sub("", ans_text).strip()
    ex = _excerpt_choices(text, ans_main)
    if ex:
        q.stem, q.options, q.answer = ex
        overall, per = _expl_by_name(expl, q.options)
        q.explanation = overall
        for o in q.options:
            o.expl = per.get(o.id, "")
        return
    if WRITTEN_CUE.search(text) and not CHOOSE_CUE.search(text) or _numbered_answer_lines(ans_main):
        # 「記入しなさい」「答えなさい」で「選べ」がない → 記述問題（穴埋めの a〜j や (1)(2) を選択肢と誤認しない）— AI補修メモより
        q.kind = "written"
        q.stem = text.strip()
        q.options, q.answer = [], []
        q.explanation = (f"【解答】{ans_main}\n\n{expl}").strip() if ans_main else expl
        return
    extra = ""
    lp = None
    if "〔" in text and _LP_RE.search(text):
        # 本文の「(a:…、b:…)」が今の版、「〔2021:①… ②…〕」は別年度の版。解答「d 陰部 / 2021は④」の先頭が今の版の正解
        lp = _labeled_paren_choices(text, re.split(r"\s*[/／]\s*", ans_main)[0])
    if lp:
        stem, opts, ans, fam, extra = lp
    else:
        stem, opts, ans, fam = split_stem_options(text, ans_main)
    if opts and not ans:
        ans = _answer_by_text(ans_main, opts)
    if opts and not ans:
        ans = _answer_for_version(text, ans_main, fam, [o.id for o in opts])
    if not opts:
        stem, opts, ans, fam = _paren_choices(text, ans_main) or (stem, opts, ans, fam)
    if not opts:
        lp = _labeled_paren_choices(text, ans_main)
        if lp:
            stem, opts, ans, fam, extra = lp
    q.stem, q.options, q.answer = stem, opts, ans
    if not opts and _looks_mcq(text, ans_main):
        q.stem = text.strip()
        q.issues = ["no_options"]
    elif not opts:
        q.kind = "written"
        q.stem = text.strip()
        q.answer = []
        q.explanation = (f"【解答】{ans_main}\n\n{expl}").strip() if ans_main else expl
    else:
        overall, per = split_explanation(expl, fam, [o.id for o in opts])
        if not any((v or "").strip() for v in per.values()) and re.search(r"【\s*(?:正(?:解|答)|誤)", expl or ""):
            per = _split_bracket_expl(expl, [o.id for o in opts], ans)
        if extra:
            overall = (overall + "\n\n" + extra).strip()
        q.explanation = overall
        for o in opts:
            o.expl = per.get(o.id, "")


_NUM_ITEM = re.compile(r"(?:^|(?<=[、。，,；;\n]))\s*([1-9](?:\s*[,，・、]\s*[1-9])*)[ \u3000]+(?=\S)")


def _num_items(body: str, ids: list) -> list:
    """「2 呼吸抑制があり…、3 夜間せん妄を…、4・5 躁状態…」→ [(["2"], "呼吸抑制があり…"), …]"""
    ms = [m for m in _NUM_ITEM.finditer(body)]
    out = []
    for i, m in enumerate(ms):
        labs = [x for x in re.findall(r"[1-9]", m.group(1)) if x in ids]
        end = ms[i + 1].start() if i + 1 < len(ms) else len(body)
        txt = body[m.end():end].strip().rstrip("、，,；;").strip()
        if labs and txt:
            out.append((labs, txt))
    return out


def _split_bracket_expl(expl: str, ids: list, ans: list) -> dict:
    """「【正解1,5】…\n【誤り】2 …、3 …、4 …」のように、見出し【】のあとに番号を並べた解説を選択肢ごとに分ける
    （AI補修メモ 2026-12-14・精神科）。分けられなければ空の dict。"""
    per: dict = {}
    parts = re.split(r"(【[^】\n]{0,24}】)", expl or "")
    for head, body in zip(parts[1::2], parts[2::2]):
        body = body.strip()
        if not body:
            continue
        items = _num_items(body, ids)
        if re.match(r"【\s*正(?:解|答)", head):
            if len(items) >= 2:
                for labs, txt in items:
                    for l_ in labs:
                        per.setdefault(l_, txt)
            else:
                for a in ans:
                    if a in ids:
                        per.setdefault(a, body)
        elif re.match(r"【\s*(?:誤|正しい|正】|不正解|その他|他の選択肢)", head):
            for labs, txt in items:
                for l_ in labs:
                    per.setdefault(l_, txt)
    others = [i for i in ids if i not in ans]
    if not any(per.get(i) for i in others):
        return {}
    return per


def expand_past(subject, row) -> list:
    """1行の過去問を、必要なら複数の問題に分ける。
    - 【2024後期 問29】【2025後期 問51】のように複数年度が1セル → 年度ごと（同じ選択肢なら1問にまとめる）
    - 症例1〜5 の記述問題 → 症例ごとの記述カード
    - 「正しいものに〇、誤りに×」の列挙 → 1文1問の○×問題
    """
    src = row.get("source", "")
    text = row.get("stem", "")
    base = sha(src, text[:80])
    out = _split_ruidai(subject, row, base)
    if out:
        return out
    out = _split_blocks(subject, row, base)
    if out:
        return out
    out = _split_tf(subject, row, base)
    if out:
        return out
    out = _split_cases(subject, row, base)
    if out:
        return out
    out = _split_numbered(subject, row, base)
    if out:
        return out
    q = _new_past(subject, row, src, base, text, row.get("answer", ""), row.get("expl", ""))
    _single_tf(q, text, row.get("answer", ""), row.get("expl", ""))
    _mark_tf(q, text, row.get("answer", ""), row.get("expl", ""))
    return [q]


# 「【○×】文」1文の○×問題（解答は ○ / ×）— 追加データ（友人のノート）の形式
MARK_TF = re.compile(r"^\s*【\s*[○〇◯]\s*[×✕✗Xx]\s*】\s*")
# 「【○×4】文」「【正誤1】文」— 番号つきの見出しを外して○×にする（解答が ○ / × だけのとき）。AI補修メモ 2026-12-09 より
MARK_TF_NUM = re.compile(r"^\s*【\s*(?:[○〇◯]\s*[×✕✗Xx]|正誤|○×問題|正誤問題)\s*[0-9０-９]*\s*[)）]?\s*】\s*")
# 「【鍼灸・出題範囲2）】文」— 見出しに数字つきの括弧があり、本文が1文で、解答が ○ / × だけのとき
HEAD_ONLY_TF = re.compile(r"^\s*【[^】\n]{1,30}】\s*")


def _bare_tf_answer(ans: str) -> bool:
    """解答欄が ○ / × （または 正・誤、「正解○」）だけ"""
    a = det(_BOILER.sub("", ans or "")).strip()
    a = re.sub(r"^(?:正解|答え?|解答)\s*[：:]?\s*", "", a)
    return bool(re.fullmatch(r"[○〇◯×✕✗]\s*(?:[（(][^）)]*[）)])?", a))


def _mark_tf(q: Question, text: str, ans: str, expl: str) -> None:
    t = det(text)
    m = MARK_TF.match(t)
    if not m and q.kind == "written" and not q.options and _bare_tf_answer(ans):
        # 選択肢が無く、解答が ○/× だけの1文（「【正誤4】…」「【鍼灸・出題範囲2）】…」）
        m = MARK_TF_NUM.match(t)
        keep_head = False
        if not m:                     # 「【鍼灸・出題範囲2）】」のような分類の見出しは問題文に残す／見出しなしの1文も
            m = HEAD_ONLY_TF.match(t) or re.match(r"^\s*", t)
            keep_head = True
        body = t[m.end():].strip() if m else ""
        one = len([x for x in body.split("\n") if x.strip()]) == 1
        if not (m and one and 8 <= len(body) <= 200) or re.search(r"どれか|選べ|選びなさい|[？?]\s*$", body):
            return
        if keep_head:
            m = re.match(r"^\s*", t)
    if not m:
        return
    toks = _tf_tokens(ans or "")
    if not toks:
        a = det(_BOILER.sub("", ans or "")).strip()
        a = re.sub(r"^(?:正解|答え?|解答)\s*[：:]?\s*", "", a)
        toks = ["ok" if a[:1] in TF_OK else "ng"] if a[:1] in TF_OK + TF_NG else []
    if not toks:
        return
    ok = toks[0] == "ok"
    q.stem = det(text)[m.end():].strip()
    q.options = [Option("○", "正しい"), Option("×", "誤り")]
    q.answer = ["○" if ok else "×"]
    q.kind = "past"
    q.flags = [f for f in q.flags if f != "○×"] + ["○×"]
    e = re.sub(r"^\s*[○〇◯×✕✗]\s*[（(](?:正しい|誤り)[）)]\s*\n?", "", (expl or "").strip())    # 「○（正しい）」の行
    e = re.sub(r"^\s*(?:正解|【正解】)\s*[○〇◯×✕✗]?[^\n]{0,12}\n?", "", e) if re.match(r"^\s*(?:正解|【正解】)\s*[○〇◯×✕✗]", e) else e
    q.explanation = e
    q.options[0 if ok else 1].expl = e
    q.issues = validate(q)
    q.hint = _rule_hint(q)


# 1つのセルに本問＋「【類題 25後 問1】」の別年度の問題が続く形式（解答は「類題 25後 問1：a」）— 追加データの形式
RUIDAI_RE = re.compile(r"【\s*類題\s*([^】]+?)\s*】")


def _split_ruidai(subject, row, base):
    text = row.get("stem", "")
    ms = list(RUIDAI_RE.finditer(text))
    if not ms:
        return []
    ans_all = _BOILER.sub("", row.get("answer", "")).strip()
    expl = row.get("expl", "")
    main_ans = "\n".join(l for l in ans_all.split("\n") if not det(l).lstrip().startswith("類題"))
    em = RUIDAI_RE.search(expl)
    main_ex = expl[:em.start()].strip() if em else expl
    parts = [(row.get("source", ""), text[:ms[0].start()].strip(), main_ans, main_ex, base)]
    for k, m in enumerate(ms):
        src = m.group(1).strip()
        end = ms[k + 1].start() if k + 1 < len(ms) else len(text)
        body = text[m.end():end].strip()
        am = re.search(r"類題\s*" + re.escape(det(src)) + r"\s*[：:]\s*([^\n]+)", det(ans_all))
        xm = re.search(r"【\s*類題\s*" + re.escape(src) + r"\s*】(.*?)(?=【\s*類題|$)", expl, re.S)
        ex = xm.group(1).strip() if xm else ""
        parts.append((src, body, am.group(1).strip() if am else "", ex, f"{base}#r{k + 1}"))
    out = []
    for src, body, ans, ex, idk in parts:
        if not body:
            continue
        ex = re.sub(r"^\s*正解\s*[a-eａ-ｅ○〇◯×✕✗]+\s*[：:]?\s*", "", ex) if ex and len(ex) < 400 else ex
        q = _new_past(subject, row, src, idk, body, ans, ex, own_cells=True)
        _mark_tf(q, body, ans, ex)
        out.append(q)
    return out


# 1つのセルに小問が番号つきで並ぶ（病理の過去問など）— AI補修メモより
#   問題: 「42歳男性。…\n58 この疾患の…（①… ②…）\n59 ○印領域の… ① … ② …\n記述：診断名」
#   解答: 「58：②　59：②　60：②④⑤　記述：潰瘍性大腸炎…」
SUBKEY_RE = re.compile(r"(?:(?<![0-9])(?:問\s*)?(\d{1,3})(?:\s*[〜~～]\s*(\d{1,3}))?|記述|構造体|疾患|根拠|診断)\s*[：:]")


def _split_numbered(subject, row, base):
    text, ans = row.get("stem", ""), _BOILER.sub("", row.get("answer", ""))
    t = det(text)
    amap = {}
    da = det(ans)
    keys = list(SUBKEY_RE.finditer(da))
    for i, m in enumerate(keys):
        if m.group(1):
            val = da[m.end():keys[i + 1].start() if i + 1 < len(keys) else len(da)].strip()
            lo = int(m.group(1))
            hi = int(m.group(2)) if m.group(2) else lo          # 「56〜58：②」は 56・57・58 の解答
            for n in range(lo, min(hi, lo + 30) + 1):
                amap.setdefault(str(n), val)
    # 番号のない部分（記述：… 構造体：… 疾患：… 根拠：…）は記述問題の解答
    w_parts = [da[m.start():keys[i + 1].start() if i + 1 < len(keys) else len(da)].strip()
               for i, m in enumerate(keys) if not m.group(1)]
    has_w = bool(w_parts) and bool(re.search(r"記述|根拠|疾患名|何か", det(text)))
    if len(amap) + has_w < 2:
        return []
    pos, last = [], -1
    for num in amap:
        m = re.search(rf"(?:^|(?<=[\s。．]))(?:問\s*)?{num}(?=[ \t]+\S)", t[last + 1:], re.M)
        if not m:
            return []
        pos.append((last + 1 + m.start(), last + 1 + m.end(), num))
        last = last + 1 + m.start()
    intro = text[:pos[0][0]].strip()
    expl = row.get("expl", "")
    src = row.get("source", "")
    unit, topic = _row_meta(row)
    out = []
    # 「記述：…」の行（最後の小問の後ろ、または小問の間にある）
    wms = list(re.finditer(r"(?:^|\n|(?<=[。．]))[ \t]*記述\s*[：:]([^\n]*)", text))
    wm = wms[0] if wms else None
    after_last = [w for w in wms if w.start() > pos[-1][1]]
    tail_end = after_last[0].start() if after_last else len(text)
    sec = intro            # いまの節の前置き（途中に「問56〜60 28歳男性…」が来たら切り替える）
    for i, (s0, e0, num) in enumerate(pos):
        end = pos[i + 1][0] if i + 1 < len(pos) else tail_end
        cut = [w.start() for w in wms if e0 <= w.start() < end]
        body = text[e0:cut[0] if cut else end].strip()
        nxt_sec = None
        hm = re.search(r"(?:^|\n|\s)問\s*\d{1,3}\s*[〜~～\-]\s*\d{1,3}\s", det(body))
        if hm:
            nxt_sec = body[hm.start():].strip()
            body = body[:hm.start()].strip()
        a = amap[num]
        q = Question(id=f"{subject}|P|{base}#n{num}", subject=subject, kind="past", unit=unit, topic=topic,
                     source=f"{src} 問{num}", label=f"過去問 {src.split(chr(10))[0][:30]} 問{num}", note=row.get("note", ""),
                     raw={"問題文・選択肢": text, "解答": row.get("answer", ""), "解説": expl, "対象": f"問{num}"},
                     seed=_seed_from(row.get("drill", "")))
        q.flags = _flags(text, row.get("note", ""))
        lead = (sec + "\n\n") if sec else ""
        tf = TF_CIRCLED.search(det(sec))
        shared = None
        if not tf and not re.search(r"[①-⑳]", body) and sec:
            # 小問に選択肢がなく、前置きに「①（広基性鋸歯状腺腫）、②（管状腺腫）」があれば共通の選択肢として使う
            _, so, _, sf = split_stem_options(sec)
            if len(so) >= 2 and sf == "circled":
                shared = so
        if tf and not re.search(r"[①-⑳]", body):
            ok = a.strip().startswith("①")
            q.stem = f"{lead}{num} {body}".strip()
            q.options = [Option("○", "正しい"), Option("×", "誤り")]
            q.answer = ["○" if ok else "×"]
            q.flags = [f for f in q.flags if f != "○×"] + ["○×"]
            note = re.sub(r"^[①②]\s*", "", a).strip()
            q.explanation = ((note + "\n") if note else "") + expl
        elif shared:
            q.stem = f"{lead}{num} {body}".strip()
            q.options = [Option(o.id, o.text) for o in shared]
            q.answer = [x for x in parse_answer(a, "circled") if x in {o.id for o in shared}]
            q.explanation = expl
            if not q.answer:
                continue
        else:
            _fill_mcq(q, f"{lead}{num} {body}", a, expl)
            if q.kind != "written" and (not q.options or not q.answer):
                continue          # 画像を選ぶ小問など（選択肢が文字でない）は出題しない
        q.hint = _rule_hint(q)
        q.issues = validate(q)
        out.append(q)
        if nxt_sec:
            sec = nxt_sec
    if has_w:
        q = Question(id=f"{subject}|P|{base}#w", subject=subject, kind="written", unit=unit, topic=topic,
                     source=f"{src} 記述", label=f"過去問 {src.split(chr(10))[0][:30]} 記述", note=row.get("note", ""),
                     raw={"問題文・選択肢": text, "解答": row.get("answer", ""), "解説": expl, "対象": "記述"},
                     seed=_seed_from(row.get("drill", "")))
        ctx = ""
        if wm and pos:      # 「記述：その根拠」だけでは何の根拠か分からない → 直前の小問（と前置き）を付ける
            lp = pos[-1]
            ctx = text[lp[1]:wm.start()].strip()
            ctx = f"{lp[2]} {ctx}" if ctx else ""
            ctx = re.sub(r"\s*\n\s*", " ", ctx)
        q.stem = ((sec + "\n\n" if sec else "") + (ctx + "\n\n" if ctx else "") + "記述：" + wm.group(1).strip()).strip() if wm else (sec or "（記述）")
        q.explanation = f"【解答】{'　'.join(w_parts)}\n\n{expl}".strip()
        q.issues = validate(q)
        out.append(q)
    return out if len(out) >= 2 else []


# 「正しいものに①、誤っているものに②」「正しい場合①、誤りは②」
TF_CIRCLED = re.compile(r"正し(?:い)?(?:もの|場合|とき)?(?:に|は|なら)?\s*①\s*[、,，]\s*誤(?:っている|り)?(?:もの|場合|とき)?(?:に|は|なら)?\s*②")


# 「（正しいものは1、誤っているものは2）」「（正しければ○、誤りなら×）」— 1文の○×問題（AI補修メモより）
SINGLE_TF = re.compile(r"[（(]\s*正し(?:い(?:もの)?|けれ)(?:は|に|なら|ば)?\s*[1１○〇◯][をにと]?(?:つけ|記入)?\s*[、,，・]\s*"
                       r"誤(?:って(?:いる|る)|り)(?:もの)?(?:は|に|なら|ば)?\s*[2２×✕][をにと]?(?:つけ|記入)?\s*[）)]")


def _single_tf(q: Question, text: str, ans: str, expl: str) -> None:
    m = SINGLE_TF.search(det(text))
    if not m or (q.options and not is_fatal(q.issues or validate(q))):
        return
    a = det(_BOILER.sub("", ans or ""))
    toks = _tf_tokens(a)
    if len(toks) == 1:
        ok = toks[0] == "ok"
    else:
        d = re.findall(r"(?<![0-9])[12](?![0-9])", a)
        if len(set(d)) != 1:
            return
        ok = d[0] == "1"
    q.stem = (text[:m.start()] + text[m.end():]).strip()
    q.options = [Option("○", "正しい"), Option("×", "誤り")]
    q.answer = ["○" if ok else "×"]
    q.kind = "past"
    q.flags = [f for f in q.flags if f != "○×"] + ["○×"]
    e = (expl or "").strip()
    q.explanation = e
    q.options[0 if ok else 1].expl = e
    q.issues = validate(q)
    q.hint = _rule_hint(q)


BLOCK_RE = re.compile(r"【\s*(?:20)?(\d{2})\s*(前期|後期|前|後)?\s*問\s*(\d+)\s*】")


def _split_blocks(subject, row, base):
    text = row.get("stem", "")
    ms = list(BLOCK_RE.finditer(det(text)))
    if len(ms) < 2:
        return []
    ans_all = _BOILER.sub("", row.get("answer", "")).strip()
    expl = row.get("expl", "")
    items = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        body = text[m.end():end].strip()
        yy, term, num = m.group(1), (m.group(2) or "")[:1], m.group(3)
        src = f"{yy}{term} 問{num}"
        am = re.search(rf"問\s*{num}\s*[：:]\s*([^／/\n]+)", det(ans_all))
        ans = am.group(1).strip() if am else ans_all
        # 解説も年度ごとに分かれていれば分ける
        em = re.search(rf"【[^】]*問\s*{num}\s*】(.*?)(?=【[^】]*問\s*\d+\s*】|$)", expl, re.S)
        ex = em.group(1).strip() if em else expl
        q = _new_past(subject, row, src, f"{base}#b{num}", body, ans, ex)
        items.append(q)
    # 同じ選択肢・同じ正解の重複（年度違いの同一問題）はまとめる
    merged = []
    for q in items:
        if q.options:
            key = (tuple(_normopt(o.text) for o in q.options), tuple(q.answer))
        else:   # 記述：解答が同じなら同一問題とみなす
            key = ("w", _normopt(q.explanation.split("\n")[0]))
        dup = next((m for m in merged if key and m[0] == key), None)
        if dup:
            dup[1].source += " / " + q.source
            dup[1].label = f"過去問 {dup[1].source}"
            if len(q.stem) > len(dup[1].stem) and not q.options:
                dup[1].stem = q.stem
        else:
            merged.append((key, q))
    return [q for _, q in merged]


def _normopt(t):
    return re.sub(r"[\s、。，,.．]", "", det(t))


TF_HEAD = re.compile(r"[○〇◯].{0,14}[×✕✗].{0,30}(記入|つけ|付け|答え)")


def _tf_tokens(ans):
    a = det(_BOILER.sub("", ans))
    a = re.sub(r"^[^：:]*[：:]", "", a.split("\n")[0])
    return ["ok" if c in TF_OK else "ng" for c in a if c in TF_OK + TF_NG]


def _split_tf(subject, row, base):
    text = row.get("stem", "")
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if not lines or not TF_HEAD.search(lines[0]):
        return []
    head, items = lines[0], lines[1:]
    # 先頭の番号・空カッコを外す
    items = [re.sub(r"^(?:[(（]\s*[)）]|\d+[.．)）]|[①-⑳])\s*", "", l) for l in items]
    toks = _tf_tokens(row.get("answer", ""))
    if len(toks) != len(items) or len(items) < 2:
        return []      # 数が合わなければ通常処理（→検証で失敗→AI補修）
    expl = row.get("expl", "")
    per = {}
    for m in re.finditer(r"(?m)^\s*(\d+)\s*[.．)）]?\s*([○〇◯×✕✗].*?)(?=^\s*\d+\s*[.．)）]?\s*[○〇◯×✕✗]|\Z)", expl, re.S):
        per[int(m.group(1))] = m.group(2).strip()
    src = row.get("source", "")
    unit, topic = _row_meta(row)
    out = []
    for k, (st, tk) in enumerate(zip(items, toks), start=1):
        q = Question(
            id=f"{subject}|P|{base}#t{k}", subject=subject, kind="past", unit=unit, topic=topic,
            source=f"{src}（{k}/{len(items)}）", label=f"過去問 {src} ○×{k}", note=row.get("note", ""),
            raw={"問題文・選択肢": text, "解答": row.get("answer", ""), "解説": expl, "対象": f"{k}番目の文"},
            seed=_seed_from(row.get("drill", "")),
            stem=f"{st}", options=[Option("○", "正しい"), Option("×", "誤り")],
            answer=["○" if tk == "ok" else "×"], flags=["○×"],
        )
        q.hint = _rule_hint(q)
        e = per.get(k, "")
        q.explanation = e
        q.options[0 if tk == "ok" else 1].expl = e
        out.append(q)
    return out


CASE_RE = re.compile(r"症例\s*(\d+)\s*[：:]")


def _split_cases(subject, row, base):
    text = row.get("stem", "")
    ms = list(CASE_RE.finditer(det(text)))
    if len(ms) < 2:
        return []
    ans = _BOILER.sub("", row.get("answer", "")).strip()
    amap = {int(m.group(1)): m.group(2).strip() for m in re.finditer(r"症例\s*(\d+)\s*[：:]\s*([^／/\n]+)", det(ans))}
    nums = [int(m.group(1)) for m in ms]
    if not all(n in amap for n in nums):
        return []
    intro = text[:ms[0].start()].strip()
    expl = row.get("expl", "")
    src = row.get("source", "")
    unit, topic = _row_meta(row)
    out = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        body = text[m.start():end].strip()
        body = re.sub(r"[（(]\s*疾患名[：:]?\s*[)）]", "", body).strip()
        n = nums[i]
        em = re.search(rf"【症例\s*{n}】(.*?)(?=【症例\s*\d+】|\Z)", expl, re.S)
        q = Question(
            id=f"{subject}|P|{base}#c{n}", subject=subject, kind="written", unit=unit, topic=topic,
            source=f"{src} 症例{n}", label=f"過去問 {src} 症例{n}", note=row.get("note", ""),
            raw={"問題文・選択肢": text, "解答": row.get("answer", ""), "解説": expl, "対象": f"症例{n}"},
            seed=_seed_from(row.get("drill", "")),
            stem=(intro + "\n\n" + body).strip(),
            explanation=f"【解答】{amap[n]}\n\n" + (em.group(1).strip() if em else ""),
        )
        q.flags = _flags(body, row.get("note", ""))
        out.append(q)
    return out


def _original_question(subject, row, i) -> Question:
    qid = row.get("qid", "") or f"O{i + 1:03d}"
    unit = norm_unit(row.get("unit", "")) or norm_unit(qid) or "未分類"
    ans_text = row.get("answer", "")
    expl = row.get("expl", "")
    choices = row.get("choices", "")
    q = Question(
        id=f"{subject}|O|{qid}", subject=subject, kind="original", unit=unit,
        topic=row.get("topic", ""), source=qid, label=qid, note=row.get("note", ""),
        raw={k: row.get(k, "") for k in ("stem", "choices", "answer", "expl", "note")},
        seed=_seed_from(row.get("result", "")),
    )
    stem0 = row.get("stem", "")
    if (re.fullmatch(r"\s*[（(]?\s*(?:記述|論述)式?\s*(?:[：:・]\s*選択肢(?:なし|無し))?\s*[)）]?\s*", choices or "") and (choices or "").strip()) \
            or (not (choices or "").strip() and re.match(r"\s*【(?:記述|論述)】", stem0) and re.match(r"\s*【解答例?】", ans_text or "")):
        # 「（記述式：選択肢なし）」／【記述】【論述】＋【解答例】→ 記述問題（AI補修メモ 2026-12-10）
        q.stem = stem0
        q.fmt = "written"
        q.options, q.answer = [], []
        a_ = re.sub(r"^\s*【解答例?】\s*", "", ans_text or "").strip()
        q.explanation = (f"【解答】{a_}\n\n{expl}").strip() if a_ else expl
        q.hint = _rule_hint(q, sub=row.get("sub", ""))
        if "確度中" in q.note:
            q.flags.append("確度中")
        return q
    if choices:
        _, opts, ans, fam = split_stem_options("\n" + choices, ans_text)
        q.stem = row.get("stem", "")
        if not opts:
            # 「選択肢」セルが改行区切りだけ（ラベルなし）の場合
            lines = [l.strip() for l in choices.split("\n") if l.strip()]
            if len(lines) >= 2:
                fam = "latin"
                opts = [Option(FAMILIES["latin"][k], l) for k, l in enumerate(lines[:10])]
                ans = parse_answer(ans_text, "latin")
    else:
        q.stem, opts, ans, fam = split_stem_options(row.get("stem", ""), ans_text)
    q.options, q.answer = opts, ans
    if not ans and opts:
        # 正解が選択肢本文で書かれている場合
        a = det(ans_text).strip()
        for o in opts:
            if a and (a == det(o.text).strip() or a.endswith(det(o.text).strip())):
                q.answer = [o.id]
    if opts:
        overall, per = split_explanation(expl, fam, [o.id for o in opts])
        if not any((v or "").strip() for v in per.values()) and re.search(r"【\s*(?:正(?:解|答)|誤)", expl or ""):
            per = _split_bracket_expl(expl, [o.id for o in opts], q.answer)
            overall = expl
        q.explanation = overall if per else expl
        for o in opts:
            o.expl = per.get(o.id, "")
    q.hint = _rule_hint(q, sub=row.get("sub", ""))
    if "確度中" in q.note:
        q.flags.append("確度中")
    return q


def _looks_mcq(text: str, ans_text: str) -> bool:
    if re.search(r"どれか|選べ|選択肢|正しいもの|誤っているもの", text):
        return True
    a = det(re.sub(r"[(（][^)）]*[)）]", "", ans_text)).strip()
    return any(parse_answer(a, f) and len(a) <= 12 for f in FAMILIES)


def _rule_hint(q: Question, sub: str = "") -> str:
    parts = []
    if q.unit and q.unit not in ("未分類", "未対応"):
        parts.append(q.unit)
    if sub:
        parts.append(sub)
    if q.topic:
        parts.append(q.topic)
    if not parts:
        return ""
    return "関連する講義・論点: " + " ／ ".join(parts)


# ---------------------------------------------------------------------------
# 見取り図・検査の流れからの自動出題
# ---------------------------------------------------------------------------
def _aliases(name: str) -> list[str]:
    parts = re.split(r"[（）()/／・、,，\s]+", name)
    al = [p for p in parts if len(p) >= 2]
    al.append(name)
    return sorted(set(al), key=len, reverse=True)


def _mask(text: str, names: list[str]) -> str:
    for n in names:
        text = text.replace(n, "〇〇")
    return text


def _short(s: str, n: int) -> str:
    s = re.sub(r"\n{2,}", "\n", s.strip())
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _mc_from_rows(subject, kind, rows, name_key, cat_key, fields, stem_tpl, hint_tpl, per_row, label_src):
    out = []
    for r in rows:
        r[name_key] = r.get(name_key, "").lstrip("★☆ ").strip()
    for i, r in enumerate(rows):
        name = r.get(name_key, "")
        if not name:
            continue
        made = 0
        for fkey, flabel in fields:
            if made >= per_row:
                break
            body = r.get(fkey, "")
            if len(body) < 15:
                continue
            same = [j for j, x in enumerate(rows) if j != i and x.get(name_key) and x.get(cat_key) == r.get(cat_key)]
            other = [j for j, x in enumerate(rows) if j != i and x.get(name_key) and j not in same]
            rnd = random.Random(sha(subject, name, fkey))
            rnd.shuffle(same); rnd.shuffle(other)
            pool = [j for j in same + other
                    if rows[j].get(name_key) != name and _short(rows[j].get(fkey, ""), 60) != _short(body, 60)]
            # 名前が重複しない4つ
            picks, seen = [], {name}
            for j in pool:
                if rows[j][name_key] not in seen:
                    picks.append(j); seen.add(rows[j][name_key])
                if len(picks) == 4:
                    break
            if len(picks) < 2:
                continue
            members = picks + [i]
            rnd.shuffle(members)
            opts, ans = [], []
            for k, j in enumerate(members):
                oid = FAMILIES["latin"][k]
                other_body = rows[j].get(fkey, "")
                expl = f"{rows[j][name_key]}の{flabel}：{_short(other_body, 90)}" if other_body else ""
                opts.append(Option(oid, rows[j][name_key], expl))
                if j == i:
                    ans = [oid]
            stem = stem_tpl.format(field=flabel) + "\n\n" + _short(_mask(body, _aliases(name)), 260)
            q = Question(
                id=f"{subject}|{kind[0].upper()}|{sha(name, fkey)}", subject=subject, kind=kind,
                unit=norm_unit(r.get("lec", "")) or "未分類", topic=name, source=label_src,
                label=f"{label_src}:{name}（{flabel}）", stem=stem, options=opts, answer=ans,
                explanation=f"正解は「{name}」。", hint=hint_tpl.format(cat=r.get(cat_key, "") or "—"),
                flags=["自動生成"],
            )
            out.append(q)
            made += 1
    return out


def _disease_questions(subject, rows):
    return _mc_from_rows(
        subject, "disease", rows, "name", "cat",
        [("dx", "検査・診断"), ("symptom", "症状"), ("cause", "病因・機序"), ("tx", "治療")],
        "次の【{field}】の特徴をもつ疾患はどれか。", "分類: {cat}", 2, "疾患見取り図",
    )


def _exam_questions(subject, rows):
    for r in rows:
        r["desc"] = "\n".join(x for x in (r.get("purpose", ""), r.get("finding", "")) if x)
    return _mc_from_rows(
        subject, "exam", rows, "name", "cat",
        [("desc", "目的・所見")], "次の説明（{field}）に当てはまる検査・評価はどれか。",
        "検査カテゴリ: {cat}", 1, "重要な検査の流れ",
    )
