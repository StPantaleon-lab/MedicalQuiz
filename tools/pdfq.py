"""PDF の試験問題（問題冊子・別冊（画像）・正答表）をルールで問題データにする。AI は使わない。

想定している形（医師国家試験の配布 PDF と同じ並び。定期試験の PDF でも同じ形なら読める）:
  問題冊子 : 「1 〜はどれか。」の行で問題が始まり、「ａ　…」〜「ｅ　…」が選択肢。
             計算問題は「解答：①．②③ g/gCr」と数字の欄（選択肢なし）。
             画像は「（別冊No. 1Ａ）を別に示す」→ 別冊 PDF に載っている。
  別冊     : 各ページに「No. 1 Ａ（A 問題 16）」の見出しと画像。見出しの下の範囲を切り出す。
  正答表   : 「A001 A」「A013 CE」「A074 040」のように 冊子記号＋問題番号 と 正答。
問題冊子のページに直接画像が貼られている場合は、その画像の位置の直前で始まった問題に付ける。
"""
from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from notebook import Option, Question, sha, validate

CIRC = "①②③④⑤⑥⑦⑧⑨⑩"
FW_OPT = "ａｂｃｄｅｆｇｈ"


def _n(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


_CJK = "\u3040-\u30ff\u3400-\u9fff\uff01-\uff5e。、「」（）・"


def _cjk(s: str) -> str:
    """OCR の文字は1字ずつ空白で区切られることがあるので、日本語どうしの間の空白を詰める。"""
    return re.sub(rf"(?<=[{_CJK}])[ \t]+(?=[{_CJK}])", "", s or "")


def _ptext(doc, page) -> str:
    t = page.get_text()
    return _cjk(t) if getattr(doc, "_scanned", False) else t


def _fitz():
    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore
    return fitz


@dataclass
class Line:
    page: int
    y: float
    x: float
    text: str


@dataclass
class PdfSet:
    questions: list = field(default_factory=list)   # Question（q._imgs = [(bytes, cap)]）
    report: list = field(default_factory=list)
    kind: str = "past"
    used: list = field(default_factory=list)        # 問題・別冊・正答表として読んだPDF（元ファイルのパス）


# ---------------------------------------------------------------------------
def page_lines(doc, top: float = 0.06, bottom: float = 0.93) -> list[Line]:
    """ページごとに、同じ高さの文字をつないだ行。上下の余白（ページ番号・柱）は除く。"""
    out = []
    for pn, page in enumerate(doc):
        H = page.rect.height
        rows: list[list] = []
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                t = "".join(s["text"] for s in l["spans"])
                if not t.strip():
                    continue
                x0, y0, x1, y1 = l["bbox"]
                if y0 < H * top or y1 > H * bottom:
                    continue
                for r in rows:
                    if abs(r[0] - y0) < 3:
                        r[1].append((x0, t))
                        break
                else:
                    rows.append([y0, [(x0, t)]])
        for y, parts in sorted(rows, key=lambda r: r[0]):
            parts.sort()
            txt = " ".join(t for _, t in parts).strip()
            out.append(Line(pn, y, parts[0][0], _cjk(txt) if getattr(doc, "_scanned", False) else txt))
    # 柱・ページ番号（数字を除くと多くのページに出てくる短い行）を除く
    from collections import Counter
    key = lambda t: re.sub(r"[\d０-９\s#]+", "", re.sub(r"[\d０-９]+", "#", _n(t))) + ("#" if re.search(r"\d", _n(t)) else "")
    cnt = Counter()
    for pn in {l.page for l in out}:
        cnt.update({key(l.text) for l in out if l.page == pn})
    n_pages = max(1, len({l.page for l in out}))
    common = {k for k, c in cnt.items() if c >= max(3, n_pages * 0.3) and len(k) < 40 and re.search(r"#", k)}
    return [l for l in out if key(l.text) not in common]


def classify(doc) -> str:
    """questions / figures / answers / ""（読めない）"""
    text = "".join(_ptext(doc, p) for p in doc)
    if len(OX_RE.findall(_n(text))) >= 2:
        return "questions"          # 「60. 文  ①正しい ②誤っている」の正誤問題
    if re.search(r"[A-F]\d{3}\s+[A-E0-9]", text) and re.search(r"正答|正解|解答", text):
        return "answers"
    if len(re.findall(r"No\.\s*\d+[\s\S]{0,14}?問題\s*\d+", _n(text))) >= 2:
        return "figures"
    if is_booklet(doc):
        return "questions"          # 定期試験の「17. 〜どれか。① …」
    if len(re.findall(r"(?m)^\s*[ａ-ｅ]　", text)) >= 10 or len(re.findall(r"(?m)^\s*[（(]?[a-e][\s.．)）]", _n(text))) >= 10:
        return "questions"
    return ""


def year_term(text: str) -> str:
    """「令和6年度 後期 本試験」「2024年度後期」→「2024後期」（再試・追試は付ける）。見つからなければ ""。"""
    t = _n(text)
    m = re.search(r"([令守今]和|平成)\s*(\d{1,2}|元)\s*年度?", t)   # OCR の読み違い（守和）も令和として扱う
    y = ""
    if m:
        n = 1 if m.group(2) == "元" else int(m.group(2))
        y = str((1988 if m.group(1) == "平成" else 2018) + n)
    else:
        m = re.search(r"(20\d\d)\s*年度?", t) or re.search(r"(?<!\d)(20\d\d)(?!\d)", t)
        y = m.group(1) if m else ""
    if not y:
        return ""
    near = t[max(0, m.start() - 40): m.end() + 60]
    term = next((x for x in ("前期", "後期") if x in near), "")
    kind = next((x for x in ("再試", "追試") if x in near), "")
    return y + term + kind


def exam_id(doc, fallback: str) -> tuple[str, str]:
    """(回, 冊子記号)。例: ("120", "A")"""
    t = _n(_ptext(doc, doc[0]))
    m = re.search(r"(?m)^\s*(\d{2,3})\s*\n?\s*([A-F])\s*$", t)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"第\s*(\d{2,3})\s*回", t)
    if m:
        return m.group(1), ""
    # 定期試験などは「年度・前期/後期」を表紙→ファイル名の順で探す（ノートの【2024後期 問29】と同じ問題をまとめるため）
    return (year_term(t[:600]) or year_term(fallback) or fallback), ""


# ---------------------------------------------------------------------------
Q_RE = re.compile(r"^\s*(\d{1,3})\s+(?![.．、)）])(\S.*)$")
Q2_RE = re.compile(r"^\s*(?:問|第)\s*(\d{1,3})\s*問?[\s　.．:：)）]*(\S.*)$")   # 定期試験の「問1」「第1問」
OPT_RE = re.compile(r"^\s*[（(]?([a-hａ-ｈ])[\s　.．)）]\s*(.*)$")
GRID_RE = re.compile(r"^[\s　\d①-⑳]+$")
# 正誤形式（定期試験）:「60. 膵ラ氏島ホルモン産生腫瘍である   ①正しい ②誤っている」
OX_RE = re.compile(r"[①1]\s*[.．:：]?\s*正し(?:い)?\s*[、,，/／]?\s*[②2]\s*[.．:：]?\s*誤(?:っ(?:ている)?|り)?")
OXNUM_RE = re.compile(r"^\s*(?:問\s*)?(\d{1,3})\s*[.．、)）:：]\s*(\S.*)$")
OX_HEAD_RE = re.compile(r"＜?\s*設\s*問\s*＞?|正しいものに\s*[①1○〇]|誤っているものに")


@dataclass
class RawQ:
    num: int
    page: int
    y: float
    stem: list = field(default_factory=list)
    opts: list = field(default_factory=list)   # [[id, text]]
    figs: list = field(default_factory=list)   # 別冊の No.
    done: bool = False


def parse_questions(lines: list[Line]) -> list[RawQ]:
    qs: list[RawQ] = []
    cur: RawQ | None = None
    expect = 1
    after_bessatsu = False
    for ln in lines:
        t = ln.text
        m = Q_RE.match(t) or Q2_RE.match(t)
        if m and cur is not None and int(m.group(1)) == cur.num and not cur.opts and not cur.figs:
            # 同じ番号で始まる行がまた来た → 前のは説明文などの誤検出だった（例: 表紙の記入例）
            qs.pop()
            expect = cur.num
            cur = None
        if m and int(m.group(1)) == expect and (cur is None or len(cur.opts) >= 2 or _is_calc(cur)):
            cur = RawQ(expect, ln.page, ln.y, [m.group(2).strip()])
            qs.append(cur)
            expect += 1
            after_bessatsu = False
            continue
        if cur is None:
            continue
        if re.match(r"^[\s　]*別[\s　]*冊[\s　]*$", t):
            after_bessatsu = True
            cur.done = True
            continue
        if after_bessatsu:
            for no in re.findall(r"No\.\s*(\d+)", _n(t)):
                cur.figs.append(int(no))
            continue
        mo = OPT_RE.match(t)
        nxt = chr(ord("a") + len(cur.opts))
        if mo and _n(mo.group(1)).lower() == nxt and (cur.opts or len(cur.stem) >= 1):
            cur.opts.append([nxt, re.sub(r"^[\s.．)）:：]+", "", mo.group(2)).strip()])
            continue
        if GRID_RE.match(t) and _is_calc(cur):
            continue
        if cur.opts:
            cur.opts[-1][1] += ("\n" if cur.opts[-1][1] else "") + t.strip()
        else:
            cur.stem.append(t.strip())
    return qs


@dataclass
class OxCase:
    stem: list = field(default_factory=list)
    stem_end: tuple = (0, 0.0)                 # 症例文の最後の行（ページ, y）
    body_start: tuple | None = None            # 設問・最初の小問の行（ページ, y）
    items: list = field(default_factory=list)  # [(番号, 文, ページ, y)]


def is_ox(doc) -> bool:
    return len(OX_RE.findall(_n("".join(_ptext(doc, p) for p in doc)))) >= 2


def parse_ox(lines: list[Line]) -> list[OxCase]:
    """正誤形式：症例文（＋図）→「＜設問＞」→ 番号つきの文が並ぶ。症例ごとに小問をまとめる。"""
    cases: list[OxCase] = []
    cur = OxCase()
    for i, ln in enumerate(lines):
        t = _n(ln.text).strip()
        if not t or re.fullmatch(r"[A-Z]{1,2}|[-‐ー\d\s]+", t):
            continue                       # 「G」のような区分記号・ページ番号
        m = OXNUM_RE.match(t)
        nxt = _n(lines[i + 1].text) if i + 1 < len(lines) else ""
        if m and (OX_RE.search(t) or OX_RE.fullmatch(nxt.strip())):
            if cur.body_start is None:
                cur.body_start = (ln.page, ln.y)
            cur.items.append((int(m.group(1)), OX_RE.sub("", m.group(2)).strip(" 　"), ln.page, ln.y))
            continue
        if OX_RE.search(t) and len(OX_RE.sub("", t).strip()) < 3:
            continue                       # 「①正しい ②誤っている」だけの行
        if OX_HEAD_RE.search(t):
            if cur.body_start is None:
                cur.body_start = (ln.page, ln.y)
            continue
        if cur.items:                      # 小問のあとに文 → 次の症例
            cases.append(cur)
            cur = OxCase()
        cur.stem.append(t)
        cur.stem_end = (ln.page, ln.y)
    if cur.items:
        cases.append(cur)
    return cases


def ox_figures(doc, case: OxCase) -> list[bytes]:
    """症例文と設問の間の範囲（写真・図が貼ってある所）を1枚の画像にする。"""
    if case.body_start is None:
        return []
    (p0, y0), (p1, y1) = case.stem_end, case.body_start
    spans = []
    if not case.stem:
        p0, y0 = p1, doc[p1].rect.height * 0.06
    else:
        y0 += 14                           # 最後の行の下から
    if p0 == p1:
        spans.append((p0, y0, y1 - 2))
    else:
        spans.append((p0, y0, doc[p0].rect.height * 0.94))
        spans.append((p1, doc[p1].rect.height * 0.06, y1 - 2))
    out = []
    for pn, a, b in spans:
        page = doc[pn]
        if b - a < 50:
            continue
        clip = page.rect & (page.rect.x0, a, page.rect.x1, b)
        has_img = any(not (r & clip).is_empty for x in page.get_images() for r in page.get_image_rects(x[0]))
        has_drw = sum(1 for d in page.get_drawings() if not (d["rect"] & clip).is_empty) >= 3
        if has_img or has_drw or getattr(doc, "_scanned", False):
            out.append(page.get_pixmap(dpi=150, clip=clip).tobytes("png"))
    return out


def _is_calc(q: RawQ) -> bool:
    return any("解答" in s and re.search(r"[①-⑳]", s) for s in q.stem)


def _join(lines) -> str:
    out = ""
    for s in lines:
        s = s.replace("　", " ").strip()
        if not s:
            continue
        # 日本語の途中で折り返した行はそのままつなぐ／英文はスペースで
        if out and re.search(r"[A-Za-z0-9,.]$", out) and re.match(r"[A-Za-z0-9(]", s):
            out += " " + s
        elif out and (out.endswith("。") or out.endswith("？") or re.match(r"^[（(]?[①-⑳]|^[ａ-ｅ]", s) or s.startswith("指導医") or s.startswith("研修医")):
            out += "\n" + s
        else:
            out += s
    return out


def parse_answers(doc) -> dict[str, dict[int, str]]:
    """{冊子記号: {問題番号: 正答}}"""
    text = "\n".join(p.get_text() for p in doc)
    out: dict[str, dict[int, str]] = {}
    for b, n, a in re.findall(r"\b([A-F])(\d{3})\s+([A-E]{1,5}|\d{1,4})(?=\s|$)", text):
        out.setdefault(b, {})[int(n)] = a
    if not out:   # 「問1 a」「1 a」形式
        for n, a in re.findall(r"(?m)^\s*問?\s*(\d{1,3})\s*[:：.．\s]\s*([a-eａ-ｅA-E]{1,5}|\d{1,4})\s*$", _n(text)):
            out.setdefault("", {})[int(n)] = a
    return out


def fill_calc(template: str, digits: str) -> str:
    t = template
    for i, d in enumerate(digits):
        t = t.replace(CIRC[i], d, 1)
    t = _n(t)
    t = re.sub(r"(?<=[\d.])\s+(?=\d)", "", t)
    return t.strip()


# ---------------------------------------------------------------------------
LABEL_RE = re.compile(r"No\.\s*(\d+)\s*([A-ZＡ-Ｚ])?\s*[（(]\s*([A-FＡ-Ｆ])?\s*問題\s*(\d+)\s*[)）]")


def figure_regions(doc) -> list[tuple[str, int, str, bytes]]:
    """別冊 → [(冊子記号, 問題番号, 見出し, PNG)]"""
    fitz = _fitz()
    out = []
    for page in doc:
        H, W = page.rect.height, page.rect.width
        labels = []
        for b in page.get_text("dict")["blocks"]:
            txt = _n("".join(s["text"] for l in b.get("lines", []) for s in l["spans"]))
            m = LABEL_RE.search(txt)
            if m:
                dirs = [l.get("dir", (1, 0)) for l in b.get("lines", [])]
                labels.append((b["bbox"], m, dirs[0] if dirs else (1, 0)))
        if not labels:
            continue
        labels.sort(key=lambda x: x[0][1])
        imgs = [r for x in page.get_images() for r in page.get_image_rects(x[0])]
        above = bool(imgs) and min(r.y0 for r in imgs) < labels[0][0][1] - 5   # 見出しが画像の下にある配置
        top, bottom = H * 0.06, H * 0.89
        for i, (bb, m, d) in enumerate(labels):
            vertical = abs(d[1]) > abs(d[0])
            if len(labels) == 1 and vertical:
                y0, y1 = top, bottom
            elif len(labels) == 1:
                y0, y1 = (top, bb[1]) if above else (bb[3], bottom)
            elif above:
                y0 = labels[i - 1][0][3] if i else top
                y1 = bb[1]
            else:
                y0 = bb[3]
                y1 = labels[i + 1][0][1] if i + 1 < len(labels) else bottom
            clip = fitz.Rect(W * 0.05, y0, W * 0.95, y1)
            pix = page.get_pixmap(dpi=150, clip=clip)
            png = _trim(pix.tobytes("png"), rotate=(d[1] != 0 and abs(d[1]) > abs(d[0])) and d[1])
            no, sub, book, qn = m.group(1), _n(m.group(2) or ""), _n(m.group(3) or ""), int(m.group(4))
            out.append((book, qn, f"別冊 No.{no}{(' ' + sub) if sub else ''}", png))
    return out


def _trim(png: bytes, rotate=0) -> bytes:
    """白い余白を切り、縦書きの見出しのページ（横長の図）は回転して正立させる。"""
    try:
        from PIL import Image, ImageChops  # type: ignore
    except ImportError:
        return png
    im = Image.open(io.BytesIO(png)).convert("RGB")
    bg = Image.new("RGB", im.size, (255, 255, 255))
    diff = ImageChops.difference(im, bg).convert("L").point(lambda v: 255 if v > 24 else 0)
    box = diff.getbbox()
    if box:
        pad = 8
        im = im.crop((max(0, box[0] - pad), max(0, box[1] - pad), min(im.width, box[2] + pad), min(im.height, box[3] + pad)))
    if rotate:
        im = im.rotate(-90 if rotate < 0 else 90, expand=True)
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def inline_images(doc, raws: list[RawQ]) -> dict[int, list[bytes]]:
    """問題冊子のページに直接貼られた画像 → 直前に始まった問題へ。"""
    fitz = _fitz()
    out: dict[int, list[bytes]] = {}
    starts = sorted((r.page, r.y, r.num) for r in raws)
    for pn, page in enumerate(doc):
        for x in page.get_images():
            for rect in page.get_image_rects(x[0]):
                if rect.width < 60 or rect.height < 40:
                    continue
                if rect.width * rect.height > 0.6 * page.rect.width * page.rect.height:
                    continue      # ページ全体のスキャン画像（OCR したPDF）は除く → scan_crops で問題ごとに切り出す
                prev = [s for s in starts if (s[0], s[1]) <= (pn, rect.y0 + 1)]
                if not prev:
                    continue
                pix = page.get_pixmap(dpi=150, clip=rect)
                out.setdefault(prev[-1][2], []).append(pix.tobytes("png"))
    return out


FIG_WORDS = re.compile(r"写真|図|画像|像を|所見を示す|示す|別冊|心電図|X線|CT|MRI|エコー|グラフ|表")


def scan_crops(doc, raws: list[RawQ]) -> dict[int, list[bytes]]:
    """スキャンPDF：図・写真を含みそうな問題は、その問題の範囲（次の問題の手前まで）を画像にして付ける。"""
    out: dict[int, list[bytes]] = {}
    starts = sorted((r.page, r.y, r.num) for r in raws)
    for i, (pn, y, num) in enumerate(starts):
        r = next(x for x in raws if x.num == num)
        if not FIG_WORDS.search(" ".join(r.stem)):
            continue
        page = doc[pn]
        nxt = starts[i + 1] if i + 1 < len(starts) else None
        y1 = nxt[1] - 2 if nxt and nxt[0] == pn else page.rect.height
        if y1 - y < 60:
            continue
        clip = page.rect & (page.rect.x0, max(0, y - 4), page.rect.x1, y1)
        out.setdefault(num, []).append(page.get_pixmap(dpi=130, clip=clip).tobytes("png"))
    return out


# ---------------------------------------------------------------------------
# 定期試験の問題冊子（「17. 〜どれか。」「① …」の形。症例 A・B… の見出しと写真が混ざる）
BQ_RE = re.compile(r"^\s*(?:問\s*)?(\d{1,3})\s*[.．](?!\d)\s*(\S.*)$")
CASE_RE = re.compile(r"^\s*[A-ZＡ-Ｚ]\s*$")
NONUM_RE = re.compile(r"^\s*[（(]?\s*番号\s*(?:な|無)し")          # 「番号なし 〜を記載しなさい」の記述欄
REF_RE = re.compile(r"上記|下記|下図|この|本症例|本例|症例|患者|写真|図|像|画像|所見|生検|標本|組織|検査|診断|本疾患|同症例")
CIRC_SPLIT = re.compile(r"([①-⑳])")


def is_booklet(doc) -> bool:
    """「17. 〜」で始まり ①〜 の選択肢が続く問題が2問以上ある（または正誤形式）。"""
    if is_ox(doc):
        return True
    n = 0
    for ln in page_lines(doc):
        if BQ_RE.match(_n(ln.text)) and not n % 1:
            n += 0.5
        elif re.match(r"^\s*①", ln.text) and n % 1:
            n += 0.5
    return n >= 2


@dataclass
class BQ:
    num: int
    page: int
    y: float
    body: list = field(default_factory=list)
    group: int = -1
    imgs: list = field(default_factory=list)
    opt_x: float = -1          # 選択肢①の行の左端（選択肢が始まったら、それより左の行は設問の外）
    last: tuple = (0, 0.0)


def _img_regions(page):
    """ページに貼られた写真・図を、近いもの同士で1つの領域にまとめる（並べた写真・番号ラベルも含めて切り出す）。"""
    fitz = _fitz()
    pr = page.rect
    rects = []
    blocks = page.get_text("dict")["blocks"]
    for b in blocks:              # 画像ブロックの枠は「見えている範囲」（get_image_rects は切り抜き前の大きさ）
        if b.get("type") != 1:
            continue
        r = fitz.Rect(b["bbox"]) & pr
        if r.is_empty or r.width < 25 or r.height < 25 or r.width * r.height > 0.6 * pr.width * pr.height:
            continue
        rects.append(r)
    merged = True
    while merged:
        merged = False
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                a, b = rects[i], rects[j]
                if not (fitz.Rect(a.x0 - 20, a.y0 - 12, a.x1 + 20, a.y1 + 12) & b).is_empty:
                    rects[i] = a | b
                    del rects[j]
                    merged = True
                    break
            if merged:
                break
    out = []
    labels = []
    for b in blocks:
        for l in b.get("lines", []):
            t = _n("".join(s["text"] for s in l["spans"])).strip()
            if t and len(t.replace(" ", "")) <= 12 and re.fullmatch(r"[\dA-Za-z\s()（）.,、:：左右上下\-→←↑↓]+", t):
                labels.append(fitz.Rect(l["bbox"]))
    for r in rects:
        u = fitz.Rect(r)
        for lb in labels:   # 写真の番号（1 2 3 4）・左右の注記
            if not (fitz.Rect(r.x0 - 4, r.y0 - 14, r.x1 + 4, r.y1 + 16) & lb).is_empty:
                u |= lb
        out.append(fitz.Rect(u.x0 - 4, u.y0 - 4, u.x1 + 4, u.y1 + 4) & pr)
    return sorted(out, key=lambda r: (r.y0, r.x0))


PAGE_HEAD_RE = re.compile(r"^\s*[＜<].{4,}[＞>]|氏\s*名|^\s*No\s*[.．]?\s*\d*\s*$|マークしてください|解答用紙|受験番号")


def parse_booklet(doc):
    """→ (問題のリスト[BQ], 症例文 {group: 文}, 画像 {group: [png]})"""
    lines = page_lines(doc, top=0.035, bottom=0.975)   # 症例の見出し「G」がページの上端近くにあることがある
    regions = {pn: _img_regions(doc[pn]) for pn in range(len(doc))}
    events = [(l.page, l.y, 0, l) for l in lines] + [(pn, r.y0, 1, r) for pn, rs in regions.items() for r in rs]
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    qs: list[BQ] = []
    groups: dict[int, list] = {}
    gfig: dict[int, list] = {}
    gid = -1
    in_case = False          # 症例文を読んでいる途中（まだ設問が出ていない）
    skip = False             # 「番号なし」の記述欄
    cur: BQ | None = None
    last = 0
    for pn, y, typ, obj in events:
        if typ == 1:          # 画像
            png = doc[pn].get_pixmap(dpi=150, clip=obj).tobytes("png")
            if gid >= 0 and (in_case or (cur is not None and cur.group == gid)):
                # 症例文の後の図 → その症例の全問／設問の後の図 → その設問と、同じ症例の以降の設問
                k = 0 if in_case else sum(1 for x in qs if x.group == gid) - 1
                gfig.setdefault(gid, []).append((k, png))
            elif cur is not None:
                cur.imgs.append(png)
            else:
                gfig.setdefault(-2, []).append((0, png))  # 最初の問題より前 → 次の問題へ
            continue
        t = obj.text.strip()               # ①②… を残すため NFKC はかけない（判定には tn を使う）
        tn = _n(t)
        if not t or re.fullmatch(r"[-‐ー\d\s/／]+", tn) or PAGE_HEAD_RE.search(tn):
            continue
        if CASE_RE.match(tn):
            gid += 1
            groups[gid] = []
            in_case, skip, cur = True, False, None
            continue
        m = BQ_RE.match(tn)
        if m and (not last or last < int(m.group(1)) <= last + 40) and obj.x < doc[pn].rect.width * 0.3:
            num = int(m.group(1))
            m2 = BQ_RE.match(t)
            text = m2.group(2) if m2 else m.group(2)
            keep = gid >= 0
            if keep and not in_case and not (cur is not None and cur.group == gid):
                keep = False        # 症例から一度外れた後の問題
            elif keep and not in_case and not REF_RE.search(text) and not OX_RE.search(text):
                keep = False        # 症例の後に続く単独問題（「〜について正しいのはどれか」）は症例から切り離す
            cur = BQ(num, pn, y, [text], gid if keep else -1, last=(pn, y))
            if -2 in gfig:
                cur.imgs += [x for _, x in gfig.pop(-2)]
            qs.append(cur)
            last, in_case, skip = num, False, False
            continue
        if NONUM_RE.match(tn):
            skip = True
            continue
        if in_case and gid >= 0:
            groups[gid].append(t)
            continue
        if cur is None or skip:
            continue
        if OX_RE.fullmatch(t.strip()) or (OX_RE.search(t) and len(OX_RE.sub("", t).strip()) < 3):
            cur.body.append(t)
            continue
        if OX_RE.search(" ".join(cur.body)) and not re.match(r"^\s*[①-⑳]", t):
            # 正誤の小問のあとに文 → 見出しの無い次の症例
            gid += 1
            groups[gid] = [t]
            in_case, cur = True, None
            continue
        if re.match(r"^\s*[①-⑳]", t):
            if cur.opt_x < 0:
                cur.opt_x = obj.x
        elif cur.opt_x >= 0:
            near = cur.last[0] == pn and y - cur.last[1] < 22
            if not (near and obj.x > cur.opt_x + 6):
                continue            # 選択肢の後の文（説明・次の症例の文など）は設問に入れない
        cur.body.append(t)
        cur.last = (pn, y)
    heads = {g: _join(v) for g, v in groups.items()}
    return qs, heads, gfig


def _split_opts(text: str):
    """「問題文 ① a ② b …」→ (問題文, [(①の番号, 文)])。①から順に並んでいる分だけ選択肢にする。"""
    parts = CIRC_SPLIT.split(text)
    stem = parts[0]
    opts = []
    for i in range(1, len(parts) - 1, 2):
        mark, body = parts[i], parts[i + 1]
        if mark in CIRC and CIRC.index(mark) == len(opts):
            opts.append(body.strip(" 　\n.．"))
        elif opts:
            opts[-1] += mark + body
        else:
            stem += mark + body
    return stem.strip(), opts


_NOTE_SPLIT = re.compile(r"(?:[ \u3000]{2,}|\n)")


def _split_note(t: str) -> tuple[str, str]:
    """選択肢の後ろの手書きの書き込み（「…みられる。  無症状」「…有用である。\n、胆嚢癌」「内視鏡的切除術  仲間外れ」）を分ける。
    → (選択肢の文, 書き込み)。書き込みらしくなければ ("元の文", "")。AI補修メモ 2026-12-09 より"""
    t = t.strip()
    m = _NOTE_SPLIT.search(t)
    if not m:
        return t, ""
    head, tail = t[:m.start()].strip(), t[m.end():].strip()
    tail_one = re.sub(r"\s+", " ", tail)
    if len(head) < 2 or not tail or len(tail_one) > 25:
        return t, ""
    if m.group(0) == "\n" and not re.match(r"[、，,～~〜]", tail) and not head.endswith("。"):
        return t, ""        # 折り返した選択肢の続き
    if m.group(0) != "\n" and not head.endswith("。") and len(tail_one) > 8:
        return t, ""
    return head, tail_one.strip(" 、，,～~〜")


def _booklet_questions(res, p, doc, subject, exam, book, answers):
    ans = answers.get(book) or answers.get("") or {}
    group = f"第{exam}回{book}" if exam.isdigit() and len(exam) <= 3 else exam
    tag = {"kokushi": "国試", "cbt": "CBT"}.get(res.kind, "")
    qs, heads, gfig = parse_booklet(doc)
    n_ox = nfig = 0
    pos: dict[int, int] = {}
    for b in qs:
        k = pos[b.group] = pos.get(b.group, -1) + 1
        body = _join(b.body)
        is_ox_q = bool(OX_RE.search(body))
        head = heads.get(b.group, "") if b.group >= 0 else ""
        head = "\n".join(x for x in head.split("\n") if not OX_HEAD_RE.search(x)).strip() if is_ox_q else head
        src = f"{group} 問{b.num}"
        if is_ox_q:
            own = OX_RE.sub("", body).strip(" 　")
            stem, opts = own, []
            options = [Option("○", "正しい"), Option("×", "誤り")]
            n_ox += 1
        else:
            stem, opts = _split_opts(body)
            options = []
            for i, t in enumerate(opts):
                txt, note = _split_note(t)
                options.append(Option(chr(ord("a") + i), txt, f"（書き込み）{note}" if note else ""))
            own = stem
        full = (head + "\n" if head else "") + stem
        q = Question(id=f"{subject}|K|{sha(group, str(b.num), own[:60])}", subject=subject, kind=res.kind,
                     unit="未分類", source=src, label=f"{tag} {src}".strip(), stem=full, options=options,
                     raw={"問題文": full, "選択肢": [[o.id, o.text] for o in options]})
        if is_ox_q:
            q.flags = ["○×"]
        a = _n(str(ans.get(b.num, ""))).strip()
        if is_ox_q:
            q.answer = ["○"] if a in ("1", "①", "○", "〇", "正") else (["×"] if a in ("2", "②", "×", "誤") else [])
        elif a:
            if a.isdigit():
                q.answer = [chr(ord("a") + int(c) - 1) for c in a if c != "0"]
            else:
                q.answer = [c for c in a.lower() if c in "abcdefgh"]
        imgs = ([x for i, x in gfig.get(b.group, []) if i <= k] if b.group >= 0 else []) + b.imgs
        q._imgs = [(x, "") for x in imgs]
        q._from_pdf = True
        q._ox_head = head
        q._ox_text = own                 # 既存の問題に画像だけ付けるときの照合用（症例文を除いた設問の文）
        nfig += len(imgs)
        if imgs or REF_RE.search(own) and re.search(r"写真|図|像|画像", full):
            q.flags.append("画像")
        if not q.answer:
            q.issues.append("no_answer")
        q.issues = sorted(set(q.issues) | set(validate(q)))
        res.questions.append(q)
    n_img_q = sum(1 for q in res.questions if q.source.startswith(group) and getattr(q, "_imgs", None))
    res.report.append(f"{p.name}: {group} {len(qs)} 問（うち正誤 {n_ox}、正答あり {sum(1 for q in res.questions if q.answer and q.source.startswith(group))}、"
                      f"図のある問題 {n_img_q}）")


# ---------------------------------------------------------------------------
def _ox_questions(res, p, doc, lines, subject, exam, book, answers):
    ans = answers.get(book) or answers.get("") or {}
    group = f"第{exam}回{book}" if exam.isdigit() and len(exam) <= 3 else exam
    n = nfig = 0
    for case in parse_ox(lines):
        figs = ox_figures(doc, case)
        nfig += len(figs)
        head = _join(case.stem)
        for num, text, _pg, _y in case.items:
            src = f"{group} 問{num}"
            stem = (head + "\n" if head else "") + text
            q = Question(id=f"{subject}|K|{sha(group, str(num), text[:60])}", subject=subject, kind=res.kind,
                         unit="未分類", source=src, label=src, stem=stem,
                         options=[Option("○", "正しい"), Option("×", "誤り")], flags=["○×"],
                         raw={"問題文": stem, "形式": "正誤（①正しい ②誤っている）"})
            a = _n(str(ans.get(num, ""))).strip()
            if a in ("1", "①", "○", "〇", "正"):
                q.answer = ["○"]
            elif a in ("2", "②", "×", "誤"):
                q.answer = ["×"]
            q._imgs = [(b, "") for b in figs]
            q._from_pdf = True
            q._ox_head = head
            q._ox_text = text                  # 既存の問題に画像だけ付けるときの照合用
            if figs or re.search(r"写真|図|像|所見", head):
                q.flags.append("画像")
            if not q.answer:
                q.issues.append("no_answer")
            q.issues = sorted(set(q.issues) | set(validate(q)))
            res.questions.append(q)
            n += 1
    res.report.append(f"{p.name}: {group} 正誤問題 {n} 問（正答あり {sum(1 for q in res.questions if q.answer and q.source.startswith(group))}、画像 {nfig} 枚）")


def parse_pdf_set(paths: list[Path], subject: str, cat_hint: str = "") -> PdfSet:
    fitz = _fitz()
    res = PdfSet()
    books, figs, answers = [], [], {}
    for p in paths:
        try:
            import ocr as _ocr
            ocr_p = _ocr.ensure_text(p)        # スキャンPDFは OCR して文字の層をつける
            if ocr_p != p:
                res.report.append(f"{p.name}: 文字がないため OCR で読み取りました（認識の誤りがありえます）")
            doc = fitz.open(ocr_p)
            doc._scanned = ocr_p != p
        except Exception as e:  # noqa: BLE001
            res.report.append(f"{p.name}: PDF を開けません（{e}）")
            continue
        c = classify(doc)
        alltext = "".join(pg.get_text() for pg in doc[:3])
        if "国家試験" in alltext or "DKIX" in alltext:
            res.kind = "kokushi"
        elif re.search(r"\bCBT\b", alltext):
            res.kind = "cbt"
        if c in ("questions", "figures", "answers"):
            res.used.append(p)
        if c == "questions":
            books.append((p, doc))
        elif c == "figures":
            figs.append((p, doc))
        elif c == "answers":
            for b, d in parse_answers(doc).items():
                answers.setdefault(b, {}).update(d)
        else:
            res.report.append(f"{p.name}: 問題・別冊・正答表のどれか判別できませんでした（読み飛ばし）")
    if cat_hint in ("kokushi", "cbt", "past"):
        res.kind = cat_hint
    fig_by: dict[tuple, list] = {}
    for p, doc in figs:
        for book, qn, cap, png in figure_regions(doc):
            fig_by.setdefault((book, qn), []).append((png, cap))
    for p, doc in books:
        exam, book = exam_id(doc, p.stem)
        lines = page_lines(doc)
        if is_booklet(doc):
            _booklet_questions(res, p, doc, subject, exam, book, answers)
            continue
        raws = parse_questions(lines)
        inl = inline_images(doc, raws)
        if getattr(doc, "_scanned", False):
            for k, v in scan_crops(doc, raws).items():
                inl.setdefault(k, []).extend(v)
        ans = answers.get(book) or answers.get("") or {}
        group = f"第{exam}回{book}" if exam.isdigit() and len(exam) <= 3 else exam
        tag = {"kokushi": "国試", "cbt": "CBT"}.get(res.kind, "")
        nfig = 0
        for r in raws:
            stem = _join(r.stem)
            src = f"{group} 問{r.num}"
            q = Question(id=f"{subject}|K|{sha(group, str(r.num), stem[:60])}", subject=subject, kind=res.kind,
                         unit="未分類", source=src, label=f"{tag} {src}".strip(),
                         raw={"問題文": stem, "選択肢": r.opts})
            a = ans.get(r.num, "")
            if _is_calc(r):
                m = re.search(r"解答[:：]\s*(.+)", stem)
                tpl = m.group(1).strip() if m else ""
                q.stem = re.sub(r"\n?解答[:：].*", "", stem).strip() + (f"\n（解答欄: {tpl}）" if tpl else "")
                q.fmt = "written"
                q.explanation = f"正解: {fill_calc(tpl, a) if tpl and a.isdigit() else a}" if a else ""
                q.answer = [a] if a else []
            else:
                q.stem = stem
                q.options = [Option(i, _join(t.split("\n"))) for i, t in r.opts]
                q.answer = [c.lower() for c in a] if a and not a.isdigit() else []
            pics = [(png, cap) for png, cap in fig_by.get((book, r.num), [])]
            pics += [(b, "") for b in inl.get(r.num, [])]
            q._imgs = pics
            q._from_pdf = True
            nfig += len(pics)
            if re.search(r"別冊|(?:写真|図|像)(?:を|とを)?(?:別に)?示す", stem):
                q.flags.append("画像")
            if not a:
                q.issues.append("no_answer")
            q.issues = sorted(set(q.issues) | set(validate(q)))
            res.questions.append(q)
        res.report.append(f"{p.name}: {group} {len(raws)} 問（正答あり {sum(1 for r in raws if r.num in ans)}、画像 {nfig} 枚）")
    if not books:
        res.report.append("問題冊子の PDF が見つかりませんでした")
    return res
