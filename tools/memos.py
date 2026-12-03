"""AI補修メモ（ai_memos/）— DeepSeek が直したケースを記録し、Claude にルール化してもらうためのもの。

1件 = 1ファイル（Markdown）。先頭行が状態:
    <!-- STATUS: 未対応 -->
    <!-- STATUS: 対応済み 2026-12-05 | ルール: ○○ -->   ← Claude が書き換える
    <!-- STATUS: 対応不要 2026-12-05 | 理由: ○○ -->

同じ入力（元のセル）についてのメモは1回だけ作る（ファイル名の末尾がキー）。
中身には、元の行（replay 用 JSON）・ルール処理の結果・AI の結果・AI の見立て（pattern）を入れる。
ノートの本文を含むので ai_memos/ は git に入れない（.gitignore）。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

STATUS_RE = re.compile(r"^<!--\s*STATUS:\s*([^\s|>-]+)")


def _safe(s: str, n: int = 40) -> str:
    s = re.sub(r"[\\/:*?\"<>|\s　]+", "_", s or "").strip("_")
    return s[:n] or "item"


def _snap(q) -> dict:
    return {"kind": q.kind, "stem": q.stem,
            "options": [{"id": o.id, "text": o.text, "expl": o.expl} for o in q.options],
            "answer": list(q.answer), "explanation": q.explanation}


def snapshot(q) -> dict:
    """AI に渡す前の状態（ルール処理の結果）。"""
    d = _snap(q)
    d["issues"] = sorted(q.issues)
    return d


class Memos:
    def __init__(self, root: Path):
        self.root = root
        self.written = 0

    def _exists(self, key: str) -> bool:
        return any(self.root.rglob(f"*__{key}.md")) if self.root.exists() else False

    def _write(self, subject: str, name: str, key: str, body: str):
        if self._exists(key):
            return
        d = self.root / _safe(subject, 30)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{time.strftime('%Y%m%d')}_{_safe(name)}__{key}.md").write_text(body, "utf-8")
        self.written += 1

    @staticmethod
    def _pattern_md(pt) -> str:
        if not isinstance(pt, dict):
            return "- AIの見立て: （なし）\n"
        rp = pt.get("rule_possible")
        return (f"- AIの見立て: {'定型化できそう' if rp else ('定型化は難しそう' if rp is False else '不明')}\n"
                f"- 崩れていた点: {pt.get('what', '')}\n- 規則の案: {pt.get('rule', '')}\n")

    @staticmethod
    def _src_json(q) -> str:
        src = getattr(q, "_src", None)
        if not src:
            return "null"
        return json.dumps({"maker": src[0], "row": src[1], "index": src[2] if len(src) > 2 else 0},
                          ensure_ascii=False, indent=1)

    def fix(self, subject: str, q, before: dict, ai: dict, key: str, origin: str = "build", comment: str = ""):
        """問題の補修（origin: build＝publish 時 / site＝サイトの「AIでその場で直す」）。"""
        if not ai or not ai.get("ok", True):
            return
        # 解説を書き足しただけ（形式はルールで読めていて、AI も選択肢・正解・問題文を変えていない）なら
        # ルール化できることがないのでメモにしない
        fatal = {"no_stem", "no_options", "few_options", "no_answer", "answer_not_in_options", "dup_options"}
        if origin == "build" and not (set(before.get("issues", [])) & fatal):
            norm = lambda x: re.sub(r"\s", "", str(x or ""))
            clean = lambda x: norm(x).strip("、，,。．()（）")
            a_txt = {str(o.get("id")): clean(o.get("text")) for o in ai.get("options", [])}
            b_txt = {o["id"]: clean(o["text"]) for o in before.get("options", [])}
            # 記号の付け方（a/b/c か 語そのものか）の違いは問わず、選択肢の本文と正解の本文で比べる
            same_opts = sorted(a_txt.values()) == sorted(v for v in b_txt.values() if v)
            same_ans = sorted(a_txt.get(str(x), clean(x)) for x in ai.get("answer", [])) == \
                       sorted(b_txt.get(x, x) for x in before.get("answer", []))
            if same_opts and same_ans and not ai.get("written"):
                return
        k = re.sub(r"[^0-9a-zA-Z]", "", key)[-16:]
        res = {x: ai.get(x) for x in ("written", "kind", "stem", "options", "answer", "overall", "explanation", "answer_text", "hint")
               if ai.get(x) not in (None, "", [])}
        body = f"""<!-- STATUS: 未対応 -->
# AI補修メモ: {subject} / {q.label or q.id}

- 種類: 問題の補修（{'publish 時' if origin == 'build' else 'サイトの「AIでその場で直す」'}）
- 記録日: {time.strftime('%Y-%m-%d %H:%M')}
- 問題ID: `{q.id}`
- ルールでの判定: {', '.join(before.get('issues', [])) or '（不備なし／利用者の報告）'}
{('- 利用者のコメント: ' + comment + chr(10)) if comment else ''}{self._pattern_md(ai.get('pattern') or ai.get('_pattern'))}
## 元の行（再現用）
```json
{self._src_json(q)}
```

## ルール処理の結果（AI に渡す前）
```json
{json.dumps(before, ensure_ascii=False, indent=1)}
```

## AI の修正結果
```json
{json.dumps(res, ensure_ascii=False, indent=1)}
```
"""
        self._write(subject, q.label or q.id, k, body)

    def columns(self, subject: str, kind: str, sheet: str, keys: dict, samples: list, mapping: dict, key: str):
        k = re.sub(r"[^0-9a-zA-Z]", "", key)[-16:]
        body = f"""<!-- STATUS: 未対応 -->
# AI補修メモ: {subject} / シート「{sheet}」の列の対応付け

- 種類: 列の対応付け（見出しが既知の名前と一致しなかった）
- 記録日: {time.strftime('%Y-%m-%d %H:%M')}
- シートの種類: {kind}
- 定型化の方針: notebook.py の SHEETS["{kind}"] の別名（aliases）に見出しを足せば、次から AI は不要

## 期待している項目（キー: 既知の見出し）
```json
{json.dumps(keys, ensure_ascii=False, indent=1)}
```

## シートの先頭行（見出し候補）
```json
{json.dumps(samples[:6], ensure_ascii=False, indent=1)}
```

## AI の対応付け（キー → 列番号）
```json
{json.dumps(mapping, ensure_ascii=False, indent=1)}
```
"""
        self._write(subject, f"列_{sheet}", k, body)

    def open_count(self) -> int:
        n = 0
        for p in self.root.rglob("*.md") if self.root.exists() else []:
            first = p.read_text("utf-8", errors="ignore").split("\n", 1)[0]
            m = STATUS_RE.match(first)
            if m and m.group(1) == "未対応":
                n += 1
        return n
