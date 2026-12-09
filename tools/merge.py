"""複数の提供元（自分のノート・サイトから追加されたデータ）の問題を1つの問題ストックにまとめる。

同じ問題の判定（どちらかに当てはまれば同じ問題）:
  1. 年度・前期/後期（回）・問題番号が同じ（表記ゆれは吸収。例:「2024後期 問29」＝「24後 問29」）
     ※ 同じ提供データの中では使わない（1つのノートに同じ番号の別問題がある場合を壊さないため）
  2. 問題文と選択肢が同じ（空白・全角半角・句読点の違いだけは同じとみなす。選択肢が1つでも違えば別問題）

統合した問題は、最初に入った版の問題文・選択肢・正解を使い、
解説は提供したユーザーごとに q.ex に残す（アプリ側で 単独／優先／並列 表示を切り替える）。
"""
from __future__ import annotations

import re
import unicodedata

from notebook import Option, Question

_PUNCT = str.maketrans({"、": ",", "，": ",", "。": ".", "．": ".", "（": "(", "）": ")", "：": ":", "；": ";",
                        "「": "", "」": "", "『": "", "』": "", "〜": "~", "～": "~", "−": "-", "ー": "ー"})


def ntext(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").translate(_PUNCT)
    return re.sub(r"\s+", "", s).lower()


_TERM = [("前期", "前"), ("後期", "後"), ("本試験", "本試"), ("再試験", "再試"), ("年度", ""), ("年", "")]


def _norm_group(g: str) -> str:
    g = re.sub(r"\s+", "", unicodedata.normalize("NFKC", g)).strip("・,、/[]【】")
    for a, b in _TERM:
        g = g.replace(a, b)
    m = re.match(r"(?:20)?(\d{2})(?!\d)", g)
    if m:
        yy = m.group(1)
        g = yy + g[m.end():]
        g = re.sub(rf"(?:20)?{yy}$", "", g) or yy     # 「2023本試(婦) 2023」→「23本試(婦)」
    return g


KEY_RE = re.compile(r"((?:20)?\d{2,3}[^問/／、,;；\n【】\[\]]{0,16}?)\s*問\s*(\d{1,3})\s*([(][^)]{1,8}[)])?")


def exam_keys(source: str) -> list[list]:
    """出典の文字列から試験キー [回・期, 問番号, 小問] を取り出す（複数の出典が並んでいてもよい）。"""
    out = []
    t = unicodedata.normalize("NFKC", source or "")
    for m in KEY_RE.finditer(t):
        group = _norm_group(m.group(1))
        if not group or not re.search(r"\d", group):
            continue
        sub = re.sub(r"[\s()]", "", m.group(3) or "")
        k = [group, int(m.group(2)), sub]
        if k not in out:
            out.append(k)
    return out


_RANGE_RE = re.compile(r"((?:20)?\d{2,3}[^問/／、,;；\n【】\[\]]{0,16}?)\s*問\s*(\d{1,3})\s*[〜~～\-－‐]\s*(?:問\s*)?(\d{1,3})")


_GRAMS: dict[int, tuple] = {}


def _grams_of(b) -> set:
    """既存の問題の文＋選択肢の 4 文字の並び（照合用に問題ごとに控える）"""
    t = ntext(b.stem) + ntext("".join(getattr(o, "text", "") or "" for o in b.options))
    c = _GRAMS.get(id(b))
    if c is None or c[0] != t:
        c = _GRAMS[id(b)] = (t, {t[i:i + 4] for i in range(len(t) - 3)})
    return c[1]


def _sim(qtext: str, b) -> float:
    """こちらの文の 4 文字の並びのうち、既存の問題に含まれる割合"""
    g = {qtext[i:i + 4] for i in range(len(qtext) - 3)}
    return len(g & _grams_of(b)) / len(g) if g else 0.0


def _range_keys(q) -> list[list]:
    """出典の「2022本試(病理)問56〜58」→ 問57・問58 の鍵も（図を付ける照合用。統合には使わない）。"""
    out = []
    for m in _RANGE_RE.finditer(unicodedata.normalize("NFKC", (q.source or "") + " " + (q.label or ""))):
        a, b = int(m.group(2)), int(m.group(3))
        if a < b <= a + 10:
            g = _norm_group(m.group(1))
            out += [[g, n, ""] for n in range(a + 1, b + 1)]
    return out


def key_label(k) -> str:
    return f"{k[0]} 問{k[1]}" + (f"({k[2]})" if k[2] else "")


def _opt(o):
    return o if isinstance(o, Option) else Option(o["id"], o["text"], o.get("expl", ""))


def content_key(q: Question):
    stem = ntext(q.stem).rstrip(".")
    if len(stem) < 6:
        return None
    opts = tuple(sorted(ntext(_opt(o).text).rstrip(".") for o in q.options))
    return (q.kind if q.kind in ("disease", "exam", "lecture") else "", stem, opts)


def _same_text(a: dict, b: dict) -> bool:
    """解説の中身が同じか（表記ゆれ・空欄の選択肢解説は無視）。同じ人のデータを別ユーザーが送った場合など"""
    ea, eb = ntext(a.get("e", "")), ntext(b.get("e", ""))
    if ea != eb:
        return False
    oa, ob = a.get("o", {}), b.get("o", {})
    return all(ntext(oa[k]) == ntext(ob[k]) for k in oa.keys() & ob.keys())


def _richness(v: dict) -> int:
    return len(v.get("e", "")) + sum(len(x) for x in v.get("o", {}).values())


class Merger:
    def __init__(self, subject: str):
        self.subject = subject
        self.qs: list[Question] = []
        self.by_key: dict = {}
        self.by_content: dict = {}
        self.ids: set = set()
        self.conflicts: list[str] = []

    def add(self, q: Question, by: str, batch: str, at: int) -> str:
        """1問追加する。戻り値: "new" / "merged" """
        q.keys = q.keys or exam_keys(q.source)
        if not q.subject:
            q.subject = self.subject      # どの経路で来ても、入れ先の分野を必ず持たせる
        base = None
        for k in q.keys:
            b = self.by_key.get(tuple(k))
            if b is not None and batch not in b._batches:
                base = b
                break
        ck = content_key(q)
        if base is None and ck is not None:
            base = self.by_content.get(ck)
        if base is None and getattr(q, "_from_pdf", False):
            base = self.find_similar(q, batch)
        if base is None:
            q.by = q.by or by
            q._batches = {batch}
            q.ex = [self._variant(q, q, by, batch, at)]
            if q.id in self.ids:
                q.id = f"{q.id}~{batch[:6]}"
            self.ids.add(q.id)
            self.qs.append(q)
            self._index(q, q)
            return "new"
        self._merge(base, q, by, batch, at)
        return "merged"

    def find_similar(self, q: Question, batch: str = "", pool=None):
        """PDF から読んだ問題に対応する既存の問題（出典の書き方が違う・○×の1文だけ一致など）。1つに決まらなければ None。
        1) 年（下2桁）と問番号が同じ候補（「問56〜58」の範囲も含む）の中で、文と選択肢が一番似ているもの
        2) 問題の文（○×なら小問の1文）が既存の問題文に丸ごと含まれる
        3) 年・問番号によらず、文と選択肢の 4 文字の並びの大半が一致する問題（別の年度に同じ問題が出ている場合など）"""
        cands = [b for b in (self.qs if pool is None else pool) if not (batch and batch in getattr(b, "_batches", ()))]
        text = ntext(getattr(q, "_ox_text", "") or q.stem)
        stem = ntext(q.stem)

        def term(g):
            return "前" if "前" in g else ("後" if "後" in g else "")

        A, by_range = [], set()
        for k in q.keys or exam_keys(q.source):
            yy = re.match(r"\d{2}", str(k[0]))
            if not yy:
                continue
            for b in cands:
                rk = _range_keys(b)
                for bk in (b.keys or exam_keys(b.source)) + rk:
                    if str(bk[0])[:2] == yy.group(0) and bk[1] == k[1] and (not term(bk[0]) or not term(k[0]) or term(bk[0]) == term(k[0])):
                        if b not in A:
                            A.append(b)
                        if bk in rk:
                            by_range.add(id(b))
        qtext = text + ntext("".join(o.text for o in q.options))
        sc = {id(b): _sim(qtext, b) for b in A}
        if A:
            A.sort(key=lambda b: -sc[id(b)])
            best = A[0]
            second = sc[id(A[1])] if len(A) > 1 else 0.0
            if len(A) == 1:
                return best          # 同じ年度・問番号の既存の問題が1つだけ → 文が言い換えてあっても同じ問題とみなす
            if sc[id(best)] >= 0.2 and sc[id(best)] - second >= 0.08:
                return best
            rng = [b for b in A if id(b) in by_range]
            if len(rng) == 1 and sc[id(rng[0])] >= second - 0.05:
                return rng[0]
        if len(text) >= 8:
            B = [b for b in cands if text in ntext(b.stem) or (len(ntext(b.stem)) >= 8 and ntext(b.stem) in stem)]
            if len(B) == 1:
                return B[0]
        if len(qtext) >= 12:
            allsc = sorted(((_sim(qtext, b), i) for i, b in enumerate(cands)), reverse=True)[:2]
            if allsc and allsc[0][0] >= 0.5 and (len(allsc) == 1 or allsc[0][0] - allsc[1][0] >= 0.15):
                return cands[allsc[0][1]]
        return None

    def closest(self, q: Question, pool) -> tuple:
        """付け先が見つからないときの説明用：一番近い問題とその一致度。"""
        qtext = ntext(getattr(q, "_ox_text", "") or q.stem) + ntext("".join(o.text for o in q.options))
        best = max(((_sim(qtext, b), b) for b in pool), key=lambda x: x[0], default=(0.0, None))
        return best[1], best[0]

    def attach_images(self, q: Question, images: list, batch: str = ""):
        """答えが無いなどで問題としては使えない PDF の問題から、画像だけを対応する既存の問題に付ける。"""
        base = self.find_similar(q, batch)
        if base is None or not images:
            return None
        have = {i["id"] for i in base.images}
        base.images += [i for i in images if i["id"] not in have]
        if "画像" not in base.flags:
            base.flags.append("画像")
        head = getattr(q, "_ox_head", "")
        nh, nb = ntext(head), ntext(base.stem)
        if head and nh not in nb and not any(nh[i:i + 12] in nb for i in range(0, max(1, len(nh) - 12), 6)):
            base.stem = head + "\n" + base.stem      # 画像の説明（症例文）が無い問題には症例文を足す
        return base

    def _index(self, base, q):
        for k in q.keys:
            self.by_key.setdefault(tuple(k), base)
        ck = content_key(q)
        if ck is not None:
            self.by_content.setdefault(ck, base)

    def _variant(self, base: Question, q: Question, by: str, batch: str, at: int) -> dict:
        bopts = [_opt(o) for o in base.options]
        by_text = {ntext(o.text): o.id for o in bopts}
        ids = {o.id for o in bopts}
        omap, o_expl = {}, {}
        for o in (_opt(x) for x in q.options):
            tid = by_text.get(ntext(o.text)) or (o.id if o.id in ids else None)
            if tid:
                omap[o.id] = tid
                if o.expl:
                    o_expl[tid] = o.expl
        v = {"by": by, "b": batch, "at": at, "e": q.explanation or "", "o": o_expl}
        if q.note and q is not base:
            v["n"] = q.note
        if q is not base and q.answer:
            ans = sorted(omap.get(a, a) for a in q.answer) if bopts else list(q.answer)
            if bopts and ans != sorted(base.answer):
                v["ans"] = ans
                self.conflicts.append(f"{base.label or base.id}: 正解が提供元で異なる（{base.by or '最初の版'}: "
                                      f"{','.join(base.answer)} ／ {by}: {','.join(ans)}）")
        return v

    def _merge(self, base: Question, q: Question, by: str, batch: str, at: int):
        for k in q.keys:
            if k not in base.keys:
                base.keys.append(k)
        parts = [x for x in re.split(r"\s+/\s+|／", base.source or "") if x.strip()]
        seen = {ntext(x) for x in parts}
        for x in re.split(r"\s+/\s+|／", q.source or ""):
            if x.strip() and ntext(x) not in seen:
                parts.append(x.strip())
                seen.add(ntext(x))
        base.source = " / ".join(parts)
        have = {i["id"] for i in base.images}
        base.images += [i for i in q.images if i["id"] not in have]
        if q.id != base.id and q.id not in base.aka:
            base.aka.append(q.id)
        base.aka += [a for a in q.aka if a not in base.aka and a != base.id]
        if "画像" in q.flags and "画像" not in base.flags:
            base.flags.append("画像")
        v = self._variant(base, q, by, batch, at)
        same = next((x for x in base.ex if x["by"] == by), None)
        dup = next((x for x in base.ex if x["by"] != by and _same_text(x, v)), None)
        if same is None and dup is not None:
            # 中身が同じ解説は1つにまとめる（選択肢解説が多い方を残す）
            if _richness(v) > _richness(dup):
                for k, t in v["o"].items():
                    dup["o"].setdefault(k, t)
            self.dups = getattr(self, "dups", 0) + 1
        elif same is None:
            base.ex.append(v)
        elif same["b"] != batch:
            if at >= same["at"]:            # 同じ人の新しいデータ → 差し替え
                base.ex[base.ex.index(same)] = v
        elif _richness(v) > _richness(same):  # 同じデータ内の重複 → 詳しい方
            base.ex[base.ex.index(same)] = v
        base._batches.add(batch)
        self._index(base, q)

    def result(self) -> list[Question]:
        for q in self.qs:
            q._bt = sorted(q._batches)
            if len(q.ex) <= 1:
                q.ex = []          # 解説が1つだけなら従来どおり（データを軽く）
        return self.qs
