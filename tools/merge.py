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
