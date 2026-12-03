"""DeepSeek API による補修。ルール処理で失敗判定されたものだけを送る。

- 結果は .cache/ai_cache.json に保存し、同じ入力では二度と呼ばない。
- 返ってきたものも notebook.validate で再検証し、通らなければ不採用。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from notebook import Option, Question, validate, is_fatal, sha

API_URL = os.environ.get("DEEPSEEK_API_URL", "https://api.deepseek.com/chat/completions")
MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-v4-flash")


class AI:
    def __init__(self, cache_path: Path, enabled: bool = True, batch: int = 6):
        self.key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        self.enabled = enabled and bool(self.key)
        self.cache_path = cache_path
        self.batch = batch
        self.calls = 0
        self.cache_hits = 0
        try:
            self.cache = json.loads(cache_path.read_text("utf-8"))
        except Exception:
            self.cache = {}

    def save(self):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cache, ensure_ascii=False), "utf-8")
        tmp.replace(self.cache_path)

    # ------------------------------------------------------------------
    def _chat(self, system: str, user: str, max_tokens: int = 4000) -> dict | None:
        body = json.dumps({
            "model": MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }).encode("utf-8")
        for attempt in range(3):
            req = urllib.request.Request(API_URL, data=body, headers={
                "Content-Type": "application/json", "Authorization": f"Bearer {self.key}",
                "User-Agent": "med-quiz-publish/1.0"})
            try:
                self.calls += 1
                with urllib.request.urlopen(req, timeout=180) as r:
                    data = json.loads(r.read().decode("utf-8"))
                txt = data["choices"][0]["message"]["content"]
                return json.loads(txt)
            except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as e:
                print(f"  [AI] 呼び出し失敗（{attempt + 1}/3）: {e}")
                time.sleep(2 * (attempt + 1))
        return None

    # ------------------------------------------------------------------
    FIX_SYSTEM = """あなたは医学試験問題データの整形係です。Excelのセルから取り出した問題を、指定のJSONに整形します。
規則:
- 問題文・選択肢・解答・解説の医学的内容は変えない。並べ替え・分割・表記の統一だけを行う。
- 選択肢のラベル（a,b,c… / 1,2,3… など）は原文のものを id に使う。組み合わせ問題では、最後に並ぶ選択肢（解答が指すもの）を options にし、記述文 a〜e は stem に残す。
- answer は options の id の配列。原文の解答から決められなければ ok=false にする（推測で決めない）。
- 各選択肢の expl は、原文の解説から該当部分を移す。原文に記載がない選択肢だけ、60字以内で簡潔に補い、文頭に「（AI補足）」と付ける。
- overall には選択肢別でない解説（総論）を入れる。
- hint は正解を直接言わない短い手がかり（40字以内）。
- 選択肢のない記述・穴埋め問題なら written=true にし、options は空、answer_text に解答を入れる。
- pattern には、元のセルの何が崩れていて、どういう決まりなら機械的（正規表現や分割規則）に直せるかを短く書く。rule_possible は、同じ崩れ方が他の問題にも出そうで、規則で直せそうなら true。
出力は {"items":[{"key":..., "ok":true, "written":false, "stem":..., "options":[{"id":..,"text":..,"expl":..}], "answer":[..], "overall":..., "hint":..., "answer_text":"", "reason":"",
 "pattern":{"what":"崩れていた点（40字以内）","rule":"機械的に直す規則の案（80字以内）","rule_possible":true}}]} の形のJSONのみ。"""

    def fix_questions(self, qs: list[Question], fill_expl: bool = True) -> dict:
        """失敗した問題をまとめて補修。戻り値: 統計"""
        stats = {"fixed": 0, "failed": 0, "cached": 0}
        todo = []
        self.fixlog = getattr(self, "fixlog", [])
        for q in qs:
            k = "fix:" + sha(json.dumps(q.raw, ensure_ascii=False, sort_keys=True), q.kind, n=16)
            if k in self.cache:
                self.cache_hits += 1
                stats["cached"] += 1
                self._apply_fix(q, self.cache[k])
                self.fixlog.append((k, q, self.cache[k]))
            else:
                todo.append((k, q))
        if not self.enabled:
            return stats
        for i in range(0, len(todo), self.batch):
            chunk = todo[i:i + self.batch]
            payload = [{"key": k, "issues": q.issues, "cells": q.raw} for k, q in chunk]
            print(f"  [AI] 補修 {i + 1}-{i + len(chunk)} / {len(todo)}")
            res = self._chat(self.FIX_SYSTEM, json.dumps({"items": payload}, ensure_ascii=False))
            items = {it.get("key"): it for it in (res or {}).get("items", []) if isinstance(it, dict)}
            for k, q in chunk:
                it = items.get(k)
                if it is None:
                    continue
                self.cache[k] = it
                self._apply_fix(q, it)
                self.fixlog.append((k, q, it))
            self.save()
        return stats

    @staticmethod
    def _apply_fix(q: Question, it: dict):
        if not it or not it.get("ok", False):
            q.issues = list(set(q.issues) | {"ai_gave_up"})
            q.fixed_by = "ai_failed"
            return
        backup = (q.kind, q.stem, q.options, q.answer, q.explanation, q.hint)
        if it.get("written"):
            q.kind = "written"
            q.stem = it.get("stem") or q.stem
            q.options, q.answer = [], []
            at = it.get("answer_text", "")
            q.explanation = (f"【解答】{at}\n\n" if at else "") + (it.get("overall") or "")
        else:
            q.stem = it.get("stem") or q.stem
            q.options = [Option(str(o.get("id", "")).strip(), str(o.get("text", "")).strip(), str(o.get("expl", "") or "").strip())
                         for o in it.get("options", []) if isinstance(o, dict)]
            q.answer = [str(a).strip() for a in it.get("answer", [])]
            if it.get("overall"):
                q.explanation = it["overall"]
        if it.get("hint") and not q.hint.startswith("関連"):
            q.hint = it["hint"]
        elif it.get("hint"):
            q.hint = it["hint"] + "\n" + q.hint
        issues = validate(q)
        if is_fatal(issues):
            q.kind, q.stem, q.options, q.answer, q.explanation, q.hint = backup
            q.issues = list(set(q.issues) | {"ai_invalid"})
            q.fixed_by = "ai_failed"
        else:
            q.issues = issues
            q.fixed_by = "ai"
            if any("（AI補足）" in (o.expl or "") for o in q.options):
                q.flags.append("AI補足あり")

    # ------------------------------------------------------------------
    MAP_SYSTEM = """Excelシートの見出しと先頭行を見て、指定されたキーがそれぞれ何列目（0始まり）かを答えてください。
該当がなければそのキーは省略。見出し行の行番号（1始まり）を "_header_row" に入れる。
出力は {"_header_row": 1, "key": 列番号, ...} のJSONのみ。"""

    def map_columns(self, kind: str, sheet_title: str, keys: dict, samples: list) -> dict | None:
        k = "map:" + sha(kind, sheet_title, json.dumps(samples, ensure_ascii=False), n=16)
        if k in self.cache:
            self.cache_hits += 1
            return self.cache[k]
        if not self.enabled:
            return None
        print(f"  [AI] 列の対応付け: {sheet_title}")
        res = self._chat(self.MAP_SYSTEM, json.dumps(
            {"sheet": sheet_title, "keys": {kk: v for kk, v in keys.items()}, "rows": samples}, ensure_ascii=False), 800)
        if res:
            res = {kk: int(v) for kk, v in res.items() if isinstance(v, (int, float))}
            if len([kk for kk in res if not kk.startswith("_")]) >= 2:   # 空振りはキャッシュしない
                self.cache[k] = res
                self.save()
                return res
        return None

    # ------------------------------------------------------------------
    GEN_SYSTEM = """あなたは医学部の試験対策問題の作成者です。与えられた講義まとめの内容だけを根拠に、5択の単一正解問題を作ります。
規則:
- 講義内容に書かれていることだけを問う。確信が持てない内容は出題しない。
- 選択肢は a〜e。各選択肢に、なぜ正しい／誤りかを60字以内で expl に書く。
- hint は正解を直接言わない手がかり（40字以内）。topic は狙った論点（20字以内）。
出力は {"questions":[{"stem":..., "options":[{"id":"a","text":..,"expl":..}], "answer":["c"], "overall":..., "hint":..., "topic":...}]} のJSONのみ。"""

    def gen_lecture(self, subject: str, lec: dict, n: int) -> list[Question]:
        content = "\n".join(f"{k}: {lec.get(k, '')}" for k in ("title", "field", "content", "terms") if lec.get(k))
        if len(content) < 80:
            return []
        k = "gen:" + sha(subject, lec["unit"], content, str(n), n=16)
        res = self.cache.get(k)
        if res is not None:
            self.cache_hits += 1
        elif self.enabled:
            print(f"  [AI] 講義から出題: {subject} {lec['unit']}")
            res = self._chat(self.GEN_SYSTEM, f"問題数: {n}\n\n{content[:6000]}")
            if res and res.get("questions"):
                self.cache[k] = res
                self.save()
        out = []
        for j, it in enumerate((res or {}).get("questions", [])[:n]):
            q = Question(
                id=f"{subject}|A|{lec['unit']}-{sha(it.get('stem', ''), n=8)}", subject=subject, kind="lecture",
                unit=lec["unit"], topic=it.get("topic", ""), source=f"{lec['unit']} 講義まとめ",
                label=f"AI {lec['unit']}-{j + 1}", stem=it.get("stem", ""),
                options=[Option(str(o.get("id")), o.get("text", ""), o.get("expl", "")) for o in it.get("options", [])],
                answer=[str(a) for a in it.get("answer", [])], explanation=it.get("overall", ""),
                hint=it.get("hint", ""), flags=["AI作成"], fixed_by="ai",
            )
            if not is_fatal(validate(q)):
                out.append(q)
        return out
