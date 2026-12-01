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
FAMILIES = {
    "latin": list("abcdefghij"),
    "digit": list("123456789"),
    "circled": list("①②③④⑤⑥⑦⑧⑨⑩"),
    "kana": list("アイウエオカキクケコ"),
}


def _label_class(fam: str) -> str:
    if fam == "latin":
        return "a-jA-J"
    return "".join(FAMILIES[fam])


def _norm_label(fam: str, s: str) -> str:
    return s.lower() if fam == "latin" else s


@dataclass
class Marker:
    start: int   # マーカー先頭
    end: int     # 本文開始位置
    label: str
    idx: int


def find_markers(text: str, fam: str, loose: bool = False) -> list[Marker]:
    """選択肢・解説の行頭ラベルを探す。"""
    t = det(text)
    L = _label_class(fam)
    pats = []
    if fam == "circled":
        pats.append(rf"([{L}])[ \t.:、]*")
    else:
        # 「a.」「a)」「(a)」「a：」「a、」 — 直前は行頭か空白
        pats.append(rf"(?:^|(?<=[\s]))[(]?([{L}])[).:、][ \t]*")
        # 行頭の「a 」
        pats.append(rf"(?m)^[ \t]*[(]?([{L}])[ \t]+")
        if loose:
            # 解説用：「×a」「a ×」「a（×）」「a→」
            pats.append(rf"(?:^|(?<=[\s。/]))[○×◯✕〇]\s*([{L}])(?![A-Za-z])[).:、]?[ \t]*")
            pats.append(rf"(?:^|(?<=[\s。/]))[(]?([{L}])[)]?\s*(?=[○×◯✕〇]|→|[(][○×◯✕〇])")
    found: dict[int, Marker] = {}
    labels = FAMILIES[fam]
    for p in pats:
        for m in re.finditer(p, t):
            lab = _norm_label(fam, m.group(1))
            if lab not in labels:
                continue
            s = m.start()
            if s in found:
                continue
            found[s] = Marker(s, m.end(), lab, labels.index(lab))
    out = sorted(found.values(), key=lambda m: m.start)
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
    t = re.sub(r"[(（][^)）]*[)）]", " ", t)        # 括弧内の注記を除く
    t = t.split("\n")[0]
    L = _label_class(fam)
    m = re.match(rf"^[\s]*(?:正解|正答|解答|答え|答)?[\s:=は]*([{L}](?:{_SEP}[{L}])*)(?![A-Za-z0-9])", t)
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

    def public(self) -> dict:
        d = asdict(self)
        d.pop("issues"); d.pop("raw")
        d["options"] = [o if isinstance(o, dict) else asdict(o) for o in self.options]
        return d


FATAL = {"no_stem", "no_options", "few_options", "no_answer", "answer_not_in_options", "dup_options"}


def validate(q: Question) -> list[str]:
    """失敗判定。FATAL のものはAI補修しないと出題できない。"""
    issues = []
    if q.kind == "written":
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
    if opts and q.kind in ("past", "original"):
        expls = [(o.expl if isinstance(o, Option) else o.get("expl", "")) for o in opts]
        n = sum(1 for e in expls if e.strip())
        if n == 0:
            issues.append("expl_missing")
        elif n < len(opts):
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
                opts.append(Option(m.label, text[m.end:end].strip()))
            stem = text[:run[0].start].strip()
            ans = parse_answer(answer_text, fam) if answer_text else []
            consistent = bool(ans) and set(ans) <= {o.id for o in opts}
            score = (1 if consistent else 0, run[0].start, len(run))
            if best is None or score > best[0]:
                best = (score, stem, opts, ans if consistent else [], fam)
    if best is None:
        return text.strip(), [], [], ""
    _, stem, opts, ans, fam = best
    return stem, opts, ans, fam


def split_explanation(expl: str, fam: str, option_ids: list[str]) -> tuple[str, dict[str, str]]:
    """解説を「全体」と「選択肢ごと」に分ける。"""
    if not expl or not fam:
        return expl, {}
    ms = [m for m in find_markers(expl, fam, loose=True) if m.label in option_ids]
    chosen: list[Marker] = []
    for m in ms:
        if not chosen or m.idx > chosen[-1].idx:
            chosen.append(m)
    if len(chosen) < max(2, len(option_ids) // 2):
        return expl, {}
    per = {}
    for i, m in enumerate(chosen):
        end = chosen[i + 1].start if i + 1 < len(chosen) else len(expl)
        seg = expl[m.start:end].strip()
        # 先頭のラベル（「a：」「(a)」）は外し、○×は残す
        seg = re.sub(r"^[(（]?[^\s)）.．:：、○×◯✕〇]{1}[)）]?[.．:：、]?\s*", "", seg, count=1) if det(seg[:1]).lower() == m.label or seg[:1] in "(（" else seg
        per[m.label] = seg.strip()
    overall = expl[:chosen[0].start].strip()
    return overall, per


# ---------------------------------------------------------------------------
# シート・列の検出
# ---------------------------------------------------------------------------
SHEETS = {
    "past": (["問題解説"], {
        "source": ["出典"], "stem": ["問題文"], "answer": ["解答", "正解"], "expl": ["解説"],
        "note": ["確度", "備考"], "related": ["関連知識"], "drill": ["演習"], "unit": ["分配単元"],
        "topic": ["分配論点"],
    }, ["stem", "answer"]),
    "original": (["オリジナル問題"], {
        "qid": ["問題ID"], "unit": ["単元"], "sub": ["小項目"], "topic": ["論点"], "stem": ["問題文"],
        "choices": ["選択肢"], "answer": ["正解", "解答"], "expl": ["解説"], "note": ["確度", "備考"],
        "result": ["結果"],
    }, ["stem", "answer"]),
    "lecture": (["講義スライドまとめ", "講義まとめ"], {
        "no": ["No", "番号"], "field": ["分野"], "title": ["タイトル"], "content": ["内容"],
        "terms": ["略語", "重要語句"], "quote": ["引用", "解説"],
    }, ["title"]),
    "disease": (["見取り図"], {
        "cat": ["分類"], "name": ["疾患名"], "cause": ["病因", "機序"], "symptom": ["症状"],
        "dx": ["検査・診断", "診断"], "tx": ["治療"], "lec": ["対応講義"],
    }, ["name"]),
    "exam": (["重要な検査", "検査の流れ"], {
        "cat": ["検査カテゴリ", "カテゴリ"], "name": ["検査名"], "purpose": ["目的", "原理"],
        "finding": ["所見", "ポイント"], "disease": ["関連疾患"], "lec": ["対応講義"],
    }, ["name"]),
}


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


def iter_rows(ws, hr, cmap):
    for r in ws.iter_rows(min_row=hr + 1, values_only=True):
        row = {k: clean(r[j]) if j < len(r) else "" for k, j in cmap.items()}
        if any(row.values()):
            yield row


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


def load_notebook(path: Path, column_overrides: dict | None = None) -> Notebook:
    """column_overrides: {kind: {key: col_index}}（AIによる列対応の結果）"""
    subject = subject_from_filename(path)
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
        for i, row in enumerate(iter_rows(ws, hr, cmap)):
            qs.append(_past_question(subject, row, i))

    # オリジナル問題
    ws, hr, cmap = get("original")
    if ws:
        for i, row in enumerate(iter_rows(ws, hr, cmap)):
            qs.append(_original_question(subject, row, i))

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


def _related_unit(text: str) -> tuple[str, str]:
    m = re.search(r"L\s*(\d+)\s*(?:[（(]([^）)]*)[）)])?", det(text or ""))
    if not m:
        return "", ""
    return f"L{int(m.group(1))}", (m.group(2) or "")


def _past_question(subject, row, i) -> Question:
    src = row.get("source", "")
    text = row.get("stem", "")
    ans_text = row.get("answer", "")
    expl = row.get("expl", "")
    note = row.get("note", "")
    unit = norm_unit(row.get("unit", ""))
    topic = row.get("topic", "")
    if not unit:
        unit, t2 = _related_unit(row.get("related", ""))
        topic = topic or t2
    q = Question(
        id=f"{subject}|P|{sha(src, text[:80])}", subject=subject, kind="past",
        unit=unit or "未分類", topic=topic, source=src,
        label=f"過去問 {src}".strip(), note=note,
        raw={"問題文・選択肢": text, "解答": ans_text, "解説": expl, "確度・備考": note},
        seed=_seed_from(row.get("drill", "")),
    )
    stem, opts, ans, fam = split_stem_options(text, ans_text)
    q.stem, q.options, q.answer = stem, opts, ans
    if not opts and _looks_mcq(text, ans_text):
        # 選択式に見えるのに選択肢を取り出せない → 失敗としてAI補修へ
        q.stem = text.strip()
        q.issues = ["no_options"]
    elif not opts:
        # 選択肢のない問題（記述・穴埋め）→ 自己採点カード
        q.kind = "written"
        q.stem = text.strip()
        q.answer = []
        q.explanation = (f"【解答】{ans_text}\n\n{expl}").strip() if ans_text else expl
    else:
        overall, per = split_explanation(expl, fam, [o.id for o in opts])
        q.explanation = overall
        for o in opts:
            o.expl = per.get(o.id, "")
    q.hint = _rule_hint(q)
    if re.search(r"画像|写真|図|別冊|心電図|組織像", det(note)) or re.search(r"写真|画像|図を示す|別冊|を示す。", text):
        q.flags.append("画像")
    if "確度中" in note or "確度低" in note:
        q.flags.append("確度中")
    return q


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
    names = [r.get(name_key, "") for r in rows]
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
