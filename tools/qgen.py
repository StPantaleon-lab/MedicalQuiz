"""資料からオリジナル問題を自動で作る（publish のたびに、分野ごとに決めた数だけ追加）。

流れ
  1. 資料を一覧にする（学習ノートの問題以外のシート＝見取り図・検査・講義まとめ など／スライド・参考資料。
     スプレッドシートはシートごとに分ける）。資料は「断片」（数行・1ページ）に分けて ID を付ける。
  2. どの断片から何回作ったか（出題マップ）を見て、使った回数の少ない断片を選ぶ。
     サイトの設定で「優先」にした資料は選ばれやすい（他の資料も満遍なく選ぶ）。
  3. 断片ごとに「原案」（問題・選択肢・正解）を作る。見取り図・検査の行は、これまでのルール出題をそのまま原案にする。
     それ以外は AI に原案を作らせる。
  4. 原案を AI に渡し、クイズとして自然な選択問題・○×問題に整える（同じ断片から前に作った問題は避けさせる）。
  5. できた問題は notes_extra/generated/〔分野〕.json にためていき、毎回オリジナル問題として出題に加える。
     出題マップは notes_extra/generated/_map.json（同じ問題を作りにくくするため）。

設定（サイトの設定画面の奥・ノートの持ち主だけ）: 分野ごとの1回あたりの生成数・優先する資料。
"""
from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from notebook import SHEETS, Option, Question, is_fatal, sha, validate

QUESTION_SHEETS = [n for k in ("past", "original") for n in SHEETS[k][0]]
META_SHEETS = re.compile(r"進捗|対応表|除外|未受領|凡例|目次|ログ|設定|使い方|README|readme|メモ|記録")   # 管理用のシートは資料にしない
RULE_SHEETS = {k: SHEETS[k][0] for k in ("disease", "exam")}


@dataclass
class Chunk:
    id: str
    text: str
    unit: str = ""
    draft: dict | None = None     # ルールで作った原案（見取り図・検査）


@dataclass
class Material:
    id: str
    subject: str
    name: str
    kind: str                     # sheet / file
    chunks: list = field(default_factory=list)


def _cell(v) -> str:
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s in ("None", "nan") else s


def sheet_materials(subject: str, path: Path, label: str, skip_questions: bool = True) -> list[Material]:
    """xlsx をシートごとの資料にする（問題シートは除く）。"""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for ws in wb.worksheets:
        title = ws.title
        if skip_questions and any(n in title for n in QUESTION_SHEETS):
            continue
        if META_SHEETS.search(title):
            continue
        rows = [[_cell(c) for c in r] for r in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if sum(1 for c in r if c) >= 1]
        if len(rows) < 2:
            continue
        hi = next((i for i, r in enumerate(rows[:8]) if sum(1 for c in r if c) >= 2), 0)
        head = rows[hi]
        body = rows[hi + 1:]
        rule = next((k for k, ns in RULE_SHEETS.items() if any(n in title for n in ns)), "")
        per = 1 if rule else 6       # 見取り図・検査は1行（1疾患・1検査）ずつ、他は数行ずつ
        m = Material(sha(subject, label, title, n=12), subject, f"{label}／{title}", "sheet")
        lec_col = next((i for i, h in enumerate(head) if "対応講義" in h or h in ("講義", "No")), -1)
        name_col = next((i for i, h in enumerate(head) if h in ("疾患名", "検査名") or h.endswith(("疾患名", "検査名"))), 0)
        for i in range(0, len(body), per):
            grp = body[i:i + per]
            text = "\n".join(" / ".join(f"{head[j] if j < len(head) and head[j] else '列' + str(j + 1)}: {c}"
                                        for j, c in enumerate(r) if c) for r in grp)
            if len(text) < 40:
                continue
            unit = grp[0][lec_col] if 0 <= lec_col < len(grp[0]) else ""
            cid = m.id + ":" + sha(text[:400], n=10)
            m.chunks.append(Chunk(cid, text[:3000], unit=unit, draft={"rule": rule, "name": grp[0][name_col] if name_col < len(grp[0]) else ""} if rule else None))
        if m.chunks:
            out.append(m)
    return out


def file_materials(subject: str, files) -> list[Material]:
    """スライド・参考資料（PDF 化したもの）をファイルごとの資料にする（1ページ＝1断片）。xlsx はシートごと。"""
    out = []
    for f in files:
        suf = f.path.suffix.lower()
        if suf in (".xlsx", ".xlsm"):
            out += sheet_materials(subject, f.path, f.rel, skip_questions=False)
            continue
        m = Material(sha(subject, "file", f.id or f.rel, n=12), subject, f.rel, "file")
        buf, start = "", 0
        for i, t in enumerate(f.pages):   # 文字の少ないスライドは続くページとまとめる（最大3ページ）
            t = re.sub(r"[ \t]+", " ", t or "").strip()
            if not buf:
                start = i
            buf = (buf + "\n" + t).strip()
            if len(buf) >= 200 or i - start >= 2:
                if len(buf) >= 80:
                    m.chunks.append(Chunk(f"{m.id}:p{start + 1}", buf[:3000], unit=f.lec))
                buf = ""
        if len(buf) >= 80:
            m.chunks.append(Chunk(f"{m.id}:p{start + 1}", buf[:3000], unit=f.lec))
        if m.chunks:
            out.append(m)
    return out


class QGen:
    DRAFT_SYSTEM = """あなたは医学部の試験問題の作成者です。与えられた資料の断片ごとに、その内容だけを根拠にした問題の「原案」を1つ作ります。
規則:
- 資料に書かれている事実だけを問う。資料から確実に言えないことは問わない。断片が問題にならない内容（目次・連絡事項など）なら skip=true。
- 原案は、問い・選択肢（4〜5個。正解1つ）・正解・根拠（資料のどこか）を書く。○×の方が自然なら fmt="ox" にして、文を1つと正誤を書く。
- 「前に作った問題」が示された断片では、それと違う論点を問う。
出力は {"items":[{"key":..,"skip":false,"fmt":"mcq","stem":..,"choices":[{"id":"a","text":..}],"answer":["b"],"basis":..}]} のJSONのみ。"""

    POLISH_SYSTEM = """あなたは医学部の試験問題の編集者です。問題の原案を、クイズとして自然な問題に整えます。
規則:
- 医学的内容は原案と資料の範囲を出ない。誤りや曖昧さがあれば、資料に沿って直す。直せなければ ok=false。
- 選択問題（mcq）は、紛らわしすぎず、正解が1つに決まるように。選択肢は a〜e（4〜5個）。各選択肢に正誤の理由を expl（60字以内）で書く。
- ○×問題（ox）は、options を [{"id":"○","text":"正しい"},{"id":"×","text":"誤り"}] にし、answer は ["○"] か ["×"]。
- 問題文に答えをそのまま書かない。overall は全体の解説（120字以内）、hint は正解を直接言わない手がかり（40字以内）、topic は論点（20字以内）。
- 「前に作った問題」と同じ問いにしない。
出力は {"questions":[{"key":..,"ok":true,"fmt":"mcq","stem":..,"options":[{"id":"a","text":..,"expl":..}],"answer":["a"],"overall":..,"hint":..,"topic":..}]} のJSONのみ。"""

    def __init__(self, ai, gen_dir: Path, cfg: dict | None = None):
        self.ai = ai
        self.dir = gen_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg or {}
        self.map_path = self.dir / "_map.json"
        try:
            self.map = json.loads(self.map_path.read_text("utf-8"))
        except (OSError, ValueError):
            self.map = {}          # 断片ID → {"n": 作った回数, "at": 最後, "stems": [前に作った問題文…]}
        self.report: list[str] = []

    # ---------------------------------------------------------------- 保存済みの生成問題
    def _store(self, subject: str) -> Path:
        return self.dir / (re.sub(r"[\\/:*?\"<>|]", "_", subject) + ".json")

    def load(self, subject: str) -> list[Question]:
        try:
            items = json.loads(self._store(subject).read_text("utf-8"))
        except (OSError, ValueError):
            return []
        out = []
        for d in items:
            q = Question(id=d["id"], subject=subject, kind="original", unit=d.get("unit", "") or "未分類",
                         topic=d.get("topic", ""), source=d.get("source", ""), label=d.get("label", ""),
                         stem=d.get("stem", ""), options=[Option(o["id"], o.get("text", ""), o.get("expl", "")) for o in d.get("options", [])],
                         answer=d.get("answer", []), explanation=d.get("explanation", ""), hint=d.get("hint", ""),
                         flags=d.get("flags", ["AI生成"]), fixed_by="ai")
            q.issues = validate(q)
            if not is_fatal(q.issues):
                out.append(q)
        return out

    def _append(self, subject: str, qs: list[dict]):
        p = self._store(subject)
        try:
            items = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            items = []
        items += qs
        p.write_text(json.dumps(items, ensure_ascii=False, indent=1), "utf-8")

    # ---------------------------------------------------------------- 断片の選び方
    def pick(self, mats: list[Material], n: int, prio: set) -> list[tuple[Material, Chunk]]:
        rnd = random.Random(time.time())
        chosen, used = [], set()
        cnt = lambda c: (self.map.get(c.id) or {}).get("n", 0)  # noqa: E731
        for _ in range(n):
            cands = [m for m in mats if any(c.id not in used for c in m.chunks)]
            if not cands:
                break
            # 資料ごとの重み: 優先は3倍。まだあまり使っていない資料ほど選ばれやすい
            ws = []
            for m in cands:
                avg = sum(cnt(c) for c in m.chunks) / len(m.chunks)
                ws.append((3.0 if m.id in prio else 1.0) * len(m.chunks) ** 0.5 / (1.0 + avg) ** 2)   # 大きい資料ほど少し選ばれやすく
            m = rnd.choices(cands, weights=ws)[0]
            free = [c for c in m.chunks if c.id not in used]
            low = min(cnt(c) for c in free)
            c = rnd.choice([c for c in free if cnt(c) == low])
            used.add(c.id)
            chosen.append((m, c))
        return chosen

    # ---------------------------------------------------------------- 生成
    def run(self, subject: str, mats: list[Material], rule_qs: list[Question]) -> int:
        """分野ごとに設定された数だけ作ってためる。戻り値: 今回作った数。"""
        n = int((self.cfg.get("n") or {}).get(subject, self.cfg.get("default", 0)) or 0)
        if n <= 0 or not mats:
            return 0
        if not self.ai.enabled:
            self.report.append(f"[{subject}] オリジナル問題の自動生成は DEEPSEEK_API_KEY がないため見送りました")
            return 0
        prio = set(self.cfg.get("prio") or [])
        picks = self.pick(mats, n, prio)
        by_name = {}
        for q in rule_qs:
            by_name.setdefault(q.topic, []).append(q)
        drafts, need_ai = {}, []
        for m, c in picks:
            key = sha(c.id, str(time.time()), n=8)
            prev = (self.map.get(c.id) or {}).get("stems", [])[-3:]
            rq = None
            if c.draft and c.draft.get("name"):
                cands = [q for q in by_name.get(c.draft["name"].lstrip("★☆ ").strip(), [])
                         if not any(s[:30] == q.stem[:30] for s in prev)]
                rq = cands[0] if cands else None
            if rq:
                drafts[key] = {"key": key, "fmt": "mcq", "stem": rq.stem, "choices": [{"id": o.id, "text": o.text} for o in rq.options],
                               "answer": rq.answer, "basis": c.text[:800]}
            else:
                need_ai.append((key, c, prev))
            drafts.setdefault(key, None)
            drafts[key + "#m"] = (m, c, prev)
        # 原案（AI）: 5断片ずつ
        for i in range(0, len(need_ai), 5):
            part = need_ai[i:i + 5]
            user = "\n\n".join(f"## key={k}\n### 資料\n{c.text}" + (f"\n### 前に作った問題\n" + "\n".join("- " + s for s in prev) if prev else "")
                               for k, c, prev in part)
            res = self.ai._chat(self.DRAFT_SYSTEM, user, max_tokens=4000) or {}
            for it in res.get("items", []):
                if it.get("key") in drafts and not it.get("skip"):
                    drafts[it["key"]] = it
        # 整形（AI）: 5問ずつ
        keys = [k for k, v in drafts.items() if not k.endswith("#m") and v]
        made, recs = 0, []
        for i in range(0, len(keys), 5):
            part = keys[i:i + 5]
            user = "\n\n".join(
                f"## key={k}\n### 原案\n{json.dumps(drafts[k], ensure_ascii=False)}\n### 資料\n{drafts[k + '#m'][1].text[:1500]}"
                + (("\n### 前に作った問題\n" + "\n".join("- " + s for s in drafts[k + '#m'][2])) if drafts[k + '#m'][2] else "")
                for k in part)
            res = self.ai._chat(self.POLISH_SYSTEM, user, max_tokens=6000) or {}
            for it in res.get("questions", []):
                k = it.get("key")
                if k not in part or not it.get("ok", True):
                    continue
                m, c, _ = drafts[k + "#m"]
                opts = it.get("options") or []
                if it.get("fmt") == "ox":
                    opts = [{"id": "○", "text": "正しい", "expl": ""}, {"id": "×", "text": "誤り", "expl": ""}]
                d = {"id": f"{subject}|G|{sha(c.id, it.get('stem', ''), n=12)}", "unit": c.unit or "未分類", "topic": it.get("topic", ""),
                     "source": f"AI生成（{m.name}）", "label": f"AI生成 {time.strftime('%m%d')}-{made + 1}",
                     "stem": it.get("stem", ""), "options": [{"id": str(o.get("id")), "text": o.get("text", ""), "expl": o.get("expl", "")} for o in opts],
                     "answer": [str(a) for a in it.get("answer", [])], "explanation": it.get("overall", ""), "hint": it.get("hint", ""),
                     "flags": ["AI生成"] + (["○×"] if it.get("fmt") == "ox" else []), "chunk": c.id, "material": m.id, "at": int(time.time())}
                q = Question(id=d["id"], subject=subject, kind="original", stem=d["stem"],
                             options=[Option(o["id"], o["text"], o["expl"]) for o in d["options"]], answer=d["answer"], flags=d["flags"])
                if is_fatal(validate(q)):
                    continue
                recs.append(d)
                e = self.map.setdefault(c.id, {"n": 0, "stems": []})
                e["n"] += 1
                e["at"] = int(time.time())
                e["stems"] = (e["stems"] + [d["stem"][:120]])[-6:]
                made += 1
        if recs:
            self._append(subject, recs)
            self.map_path.write_text(json.dumps(self.map, ensure_ascii=False), "utf-8")
        self.report.append(f"[{subject}] オリジナル問題を自動生成: {made} 問（目標 {n}）")
        return made

    def material_list(self, mats: list[Material]) -> list[dict]:
        """サイトの設定画面に出す資料の一覧（生成した回数つき）。"""
        out = []
        for m in mats:
            used = sum((self.map.get(c.id) or {}).get("n", 0) for c in m.chunks)
            touched = sum(1 for c in m.chunks if (self.map.get(c.id) or {}).get("n"))
            out.append({"id": m.id, "subject": m.subject, "name": m.name, "kind": m.kind, "chunks": len(m.chunks),
                        "touched": touched, "made": used})
        return out
