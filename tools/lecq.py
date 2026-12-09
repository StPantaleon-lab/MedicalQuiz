"""「講義スライドまとめ」シートの「引用・解説（スライド内埋め込み問題）」列から問題を作る。

列の中身は指示書Bの書き方（自由記述）なので、次の順で読む:
  1) ルール: ○×の列挙（「１ 文 ○（理由）」）と、選択肢つきの問題（「…どれか。」＋ a.〜e. / ①〜⑤ ＋「正解 c」）
  2) ルールで読めない問題らしい部分は、AI（DeepSeek）で問題の形に抜き出す（結果はキャッシュ）
画像を見て答える問題は、その講義のスライドから該当ページを探し、図・写真の部分を切り出して付ける（attach_slide_images）。
"""
from __future__ import annotations

import re
import unicodedata

from notebook import Option, Question, sha, validate

OK, NG = "○〇◯", "×✕✗Xｘ"
_NUM = r"(?:[(（]?\s*(?:\d{1,2}|[０-９]{1,2}|[①-⑳])\s*[)）.．、:：]?)"
TF_LINE = re.compile(rf"^\s*{_NUM}\s*(?P<s>.+?)\s*(?:[→⇒:：]\s*)?(?:【\s*)?(?P<m>[{OK}{NG}])(?:\s*】)?\s*(?:[（(:：、\s]\s*(?P<e>.*?)[)）]?)?\s*$")
OPT_LINE = re.compile(r"^\s*(?:[(（]?\s*([a-eａ-ｅA-E])\s*[)）.．、:：]|([①-⑤])|([ア-オ])\s*[.．、)）:：])\s*(.+)$")
ANS_LINE = re.compile(r"(?:正解|正答|答え|解答)\s*[:：は]?\s*([a-eａ-ｅA-E①-⑤ア-オ](?:\s*[,、・と]\s*[a-eａ-ｅA-E①-⑤ア-オ])*)")
Q_HEAD = re.compile(r"どれか|選べ|選びなさい|正しい(?:もの|の)は|誤って(?:いる)?(?:もの|の)は|適切な(?:もの|の)は")
# ○×の列挙の前に置かれる主題の行（「膵管・胆管合流異常について」「SLE の治療に関して」）
PREMISE_LINE = re.compile(r"^\s*[^○〇◯×✕]{2,40}?(?:について|に関して|に関する(?:記述)?|において|の場合|では|に対して)\s*[:：。]?\s*$")
NOT_Q = re.compile(r"確度|記載なし|【補足|^\s*（.*）\s*$")
FIG_WORDS = re.compile(r"画像|写真|図|像|所見|心電図|X線|Ｘ線|CT|MRI|エコー|超音波|内視鏡|染色|組織")
_IDS = "abcde"


def _n(s) -> str:
    return unicodedata.normalize("NFKC", str(s or ""))


def _oid(raw: str) -> str:
    c = str(raw or "").strip()
    if c and c in "①②③④⑤":
        return _IDS["①②③④⑤".index(c)]
    c = _n(c).lower()
    if c in "12345" and c:
        return _IDS[int(c) - 1]
    if c in "①②③④⑤":
        return _IDS["①②③④⑤".index(c)]
    if c in "アイウエオ":
        return _IDS["アイウエオ".index(c)]
    return c


def _clean(t: str) -> str:
    return re.sub(r"\{/?[a-z]?\}", "", t or "").strip()      # 書き出しスクリプトの {r}…{/} が残っていても外す


def rule_parse(text: str):
    """→ (問題の dict のリスト, 読めずに残った問題らしい行)"""
    lines = [_clean(l) for l in (text or "").split("\n")]
    out, rest = [], []
    i = 0
    title = ""
    premise = ""        # 「膵管・胆管合流異常について」— 続く○×の文の主題（これが無いと何の話か分からない）
    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            i += 1
            continue
        if re.match(r"^\s*【[^】]*(?:テスト|問題|確認|セルフ|国試|演習|クイズ)[^】]*】\s*$", ln):
            title = ln.strip()
            premise = ""
            i += 1
            continue
        if PREMISE_LINE.match(ln) and not TF_LINE.match(ln) and not Q_HEAD.search(ln):
            premise = ln.strip(" 　:：。、")
            i += 1
            continue
        # 選択肢つきの問題
        if Q_HEAD.search(ln):
            stem, opts, j = [ln.strip()], [], i + 1
            while j < len(lines) and lines[j].strip() and not OPT_LINE.match(lines[j]) and not ANS_LINE.search(lines[j]):
                stem.append(lines[j].strip())
                j += 1
            while j < len(lines) and OPT_LINE.match(lines[j]):
                m = OPT_LINE.match(lines[j])
                oid = _oid(m.group(1) or m.group(2) or m.group(3))
                body = m.group(4).strip()
                # 選択肢の行末に答えが書いてある（「c. 〜 ← 正解」）
                if re.search(r"[←⇐]\s*(?:正解|答)", body):
                    body = re.sub(r"\s*[←⇐]\s*(?:正解|答).*$", "", body)
                    opts.append((oid, body, True))
                else:
                    opts.append((oid, body, False))
                j += 1
            ans, expl = [], []
            while (j < len(lines) and lines[j].strip() and not Q_HEAD.search(lines[j]) and not TF_LINE.match(lines[j])
                   and not re.match(r"^\s*【", lines[j])):
                m = ANS_LINE.search(lines[j])
                if m and not ans:
                    ans = [_oid(x) for x in re.split(r"[,、・と\s]+", m.group(1)) if x.strip()]
                    rest_t = lines[j][m.end():].strip(" 　:：。（）()")
                    if rest_t:
                        expl.append(rest_t)
                else:
                    expl.append(lines[j].strip())
                j += 1
            ans = ans or [o for o, _, star in opts if star]
            if len(opts) >= 3 and ans:
                out.append({"stem": "\n".join(stem), "options": [{"id": o, "text": t} for o, t, _ in opts],
                            "answer": ans, "explanation": "\n".join(expl).strip(), "title": title})
                i = j
                continue
        m = TF_LINE.match(ln)
        if m and len(_n(m.group("s"))) >= 6 and not NOT_Q.search(ln):
            ok = m.group("m") in OK
            st = m.group("s").strip(" 　→:：")
            if premise and premise not in st:
                st = f"{premise}、{st}"
            out.append({"stem": st, "options": [{"id": "○", "text": "正しい"}, {"id": "×", "text": "誤り"}],
                        "answer": ["○" if ok else "×"], "explanation": (m.group("e") or "").strip(" 　)）"), "title": title, "tf": True})
            i += 1
            continue
        if not NOT_Q.search(ln) and re.search(r"どれか|[?？]|[○〇◯×✕]|正解|答え", ln):
            rest.append(ln)
        premise = ""
        i += 1
    return out, rest


AI_SYSTEM = """あなたは医学部の講義ノートの整理係です。与えられた文章は、講義スライドに埋め込まれていた問題（国試形式の問題・確認テスト・○×）と、その解説を書き写したものです。
文章に書かれている問題だけを、そのまま問題データに抜き出してください。新しい問題を作ってはいけません。補足や解説だけの部分は問題にしません。
- 選択肢のある問題: options は [{"id":"a","text":..}, …]（a から順に）、answer は正解の id の配列。
- ○×の問題: options は [{"id":"○","text":"正しい"},{"id":"×","text":"誤り"}]、answer は ["○"] か ["×"]。
- 正解が文章から分からない問題は出力しない。
- explanation には文章にある解説（なければ空文字）。
- 画像・写真・図・心電図などを見ないと答えられない問題は needs_image を true に。
出力は {"questions":[{"stem":..,"options":[..],"answer":[..],"explanation":..,"needs_image":false}]} のJSONのみ。"""


def ai_parse(ai, subject: str, unit: str, text: str) -> list[dict]:
    if ai is None:
        return []
    k = "lecq:" + sha(subject, unit, text, n=16)
    res = ai.cache.get(k)
    if res is None and getattr(ai, "enabled", False):
        print(f"  [AI] スライド内の問題を抜き出し: {subject} {unit}")
        res = ai._chat(AI_SYSTEM, text[:6000], max_tokens=6000)
        if res is not None:
            ai.cache[k] = res
            ai.save()
    return list((res or {}).get("questions", []) or [])


def lecture_questions(subject: str, lec: dict, ai=None) -> tuple[list[Question], list[str]]:
    """1講義の「引用・解説」列 → (問題, 報告)"""
    text = lec.get("quote", "") or ""
    unit = lec.get("unit", "")
    if not text.strip() or re.fullmatch(r"\s*[（(][^）)]*(?:なし|ない)[^）)]*[）)]\s*", text):
        return [], []
    items, rest = rule_parse(text)
    report = []
    if (not items and len("".join(rest)) >= 20) or any(Q_HEAD.search(r) for r in rest):
        got = [dict(it, ai=True) for it in ai_parse(ai, subject, unit, text)]
        if len(got) > len(items):
            items = got
        if not items and rest:
            report.append(f"{unit}: 引用・解説欄に問題らしい部分がありますが、読み取れませんでした（{rest[0][:30]}…）")
    qs = []
    for j, it in enumerate(items, start=1):
        stem = _n(it.get("stem", "")).strip()
        opts = [Option(str(o.get("id", "")), str(o.get("text", "")).strip()) for o in it.get("options", []) if isinstance(o, dict)]
        ans = [str(a) for a in it.get("answer", [])]
        is_tf = [o.id for o in opts] == ["○", "×"]
        title = (it.get("title") or "").strip("【】 ")
        q = Question(
            id=f"{subject}|S|{unit}-{sha(stem, n=8)}", subject=subject, kind="slide", unit=unit,
            source=f"{unit} 講義スライド" + (f"（{title}）" if title else ""),
            label=f"スライド {unit}-{j}", stem=stem, options=opts, answer=ans,
            explanation=(it.get("explanation") or "").strip(),
            flags=(["○×"] if is_tf else []) + (["AI抽出"] if it.get("ai") else []),
            raw={"引用・解説": text[:2000], "対象": f"{j}問目"},
        )
        if is_tf and q.explanation and ans:
            q.options[0 if ans[0] == "○" else 1].expl = q.explanation
        if it.get("needs_image") or FIG_WORDS.search(stem) and re.search(r"示す|この|下の|右の|左の|以下の|見て|みられる|認める", stem):
            q.flags.append("画像")
            q._want_slide_img = True
        q.issues = validate(q)
        qs.append(q)
    return qs, report


# ------------------------------------------------------------------ 画像の問題 → スライドの該当ページから切り出す
def _crop_page(pdf_path, page_no: int) -> bytes | None:
    """ページの図・写真の部分（画像の範囲をまとめた矩形）。画像が無ければページ全体。"""
    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore
    try:
        doc = fitz.open(str(pdf_path))
        page = doc[page_no - 1]
    except Exception:  # noqa: BLE001
        return None
    R = page.rect
    rects = []
    for x in page.get_images():
        for r in page.get_image_rects(x[0]):
            r = r & R
            if r.is_empty or r.width < 40 or r.height < 40:
                continue
            if r.width * r.height > 0.92 * R.width * R.height:
                continue        # 背景いっぱいの画像（スキャン・テンプレート）は使わない
            rects.append(r)
    if rects:
        u = rects[0]
        for r in rects[1:]:
            u |= r
        u = (u + (-6, -6, 6, 6)) & R
        if u.width * u.height >= 0.08 * R.width * R.height:
            return page.get_pixmap(dpi=150, clip=u).tobytes("png")
    return page.get_pixmap(dpi=110).tobytes("png")


def attach_slide_images(qs: list[Question], files: list, report: list | None = None) -> int:
    """画像の問題に、その講義のスライドで最も近いページの図を付ける。files は slides.SlideFile（pdf と pages を持つ）。"""
    import slides as SL
    want = [q for q in qs if getattr(q, "_want_slide_img", False) and not getattr(q, "_imgs", None)]
    if not want or not files:
        return 0
    usable = [f for f in files if f.pdf and f.pages]
    if not usable:
        return 0
    tf = SL.Tfidf([SL._grams(t) for f in usable for t in f.pages])
    vecs = {id(f): [tf.vec(SL._grams(t)) for t in f.pages] for f in usable}
    n = 0
    for q in want:
        qv = tf.vec(SL._grams(" ".join([q.stem, " ".join(o.text for o in q.options), q.explanation[:300]])))
        if not qv:
            continue
        best = (0.0, None, 0)
        for f in usable:
            w = 1.5 if q.unit and f.lec == q.unit else (0.6 if f.lec else 1.0)
            for pi, pv in enumerate(vecs[id(f)]):
                if pv:
                    sc = SL._cos(qv, pv) * w
                    if sc > best[0]:
                        best = (sc, f, pi + 1)
        sc, f, pno = best
        # 「画像はスライドp.12」のようにページが書いてあれば、その講義のファイルのそのページを使う
        m = re.search(r"(?:[pP]\.?|ページ|スライド\s*p?\.?)\s*(\d{1,3})(?!\d)", _n(q.explanation + " " + q.stem + " " + q.raw.get("対象", "")))
        if m:
            own = [x for x in usable if q.unit and x.lec == q.unit and int(m.group(1)) <= len(x.pages)]
            if len(own) == 1:
                f, pno, sc = own[0], int(m.group(1)), 1.0
        if f is None or sc < 0.12:
            if report is not None:
                report.append(f"{q.label}: 画像の問題ですが、対応するスライドのページが見つかりませんでした")
            continue
        png = _crop_page(f.pdf, pno)
        if png:
            q._imgs = [(png, f"{f.rel} p.{pno}")]
            n += 1
    return n
