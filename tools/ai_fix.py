"""AI（Groq ／ Shaar ／ DeepSeek）による補修。ルール処理で失敗判定されたものだけを送る。

- 結果は .cache/ai_cache.json に保存し、同じ入力では二度と呼ばない。
- 返ってきたものも notebook.validate で再検証し、通らなければ不採用。
"""
from __future__ import annotations

import netfix  # noqa: F401,E402  名前解決（DNS）の一時的な失敗に強くする
import json
import re
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from notebook import Option, Question, validate, is_fatal, sha

API_URL = os.environ.get("DEEPSEEK_API_URL", "https://api.deepseek.com/chat/completions")
MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-v4-flash")
NAMES = {"groq": "Groq", "shaar": "Shaar", "deepseek": "DeepSeek"}
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # Shaar（Tailscale の中）へはプロキシを通さない


def providers() -> dict:
    """使える AI（キーがあるもの）"""
    out = {}
    if os.environ.get("GROQ_API_KEY", "").strip():
        out["groq"] = {"url": os.environ.get("GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions"),
                       "key": os.environ["GROQ_API_KEY"].strip(), "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
                       "timeout": 120}
    if os.environ.get("SHAAR_KEY", "").strip():
        out["shaar"] = {"url": os.environ.get("SHAAR_URL", "https://shaar.tail6e62b3.ts.net/v1").rstrip("/") + "/chat/completions",
                        "key": os.environ["SHAAR_KEY"].strip(), "model": "shaar-thread", "no_system": True, "direct": True,
                        "timeout": int(os.environ.get("SHAAR_TIMEOUT", "600"))}
    if os.environ.get("DEEPSEEK_API_KEY", "").strip():
        out["deepseek"] = {"url": API_URL, "key": os.environ["DEEPSEEK_API_KEY"].strip(), "model": MODEL, "timeout": 240}
    return out


def order(selected: str = "") -> list:
    """選んだ AI → 使えないときは Shaar・Groq → DeepSeek の順に切り替える"""
    sel = (selected or os.environ.get("AI_PROVIDER", "") or "groq").strip().lower()
    pv = providers()
    return [n for n in dict.fromkeys([sel, "shaar", "groq", "deepseek"]) if n in pv]



# 解説が足りないだけの不備（選択肢・正解はルールで読めている）
EXPL_ONLY = {"expl_missing", "expl_partial"}

def for_domain(text: str, d: str | None = None) -> str:
    """プロンプトの「医学」を、このサイトの分野（.env の SITE_DOMAIN。空なら医学）に置き換える。Worker の forDomain と同じ"""
    d = (os.environ.get("SITE_DOMAIN", "") if d is None else d).strip()
    if not d or d == "医学":
        return text
    for a, b in (("医学部生", f"{d}の受験者"), ("医学部の", f"{d}の"), ("医学試験", f"{d}の試験"),
                 ("一般的な医学知識", f"一般的な{d}の知識"), ("医学的内容", "内容"), ("医学的に", "内容に照らして"), ("医学", d)):
        text = text.replace(a, b)
    return text

class AI:
    FAIL_STOP = int(os.environ.get("AI_FAIL_STOP", "2") or 2)   # 同じ AI が何回呼べなかったら、その publish では諦めるか
    def __init__(self, cache_path: Path, enabled: bool = True, batch: int = 4):
        self.pv = providers()
        self.order = order()
        self.down: dict = {}          # この publish 中に使えなくなった AI（名前 → 理由）
        self.down_at: dict = {}
        self.nfail: dict = {}         # AI ごとの「呼べなかった」回数（この publish 中）。2回で以後は呼ばない
        self.used: dict = {}          # AI ごとの呼び出し回数
        self.key = "1" if self.order else ""
        self.enabled = enabled and bool(self.order)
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
    def select(self, name: str):
        """サイトで選んだ AI（.env の AI_PROVIDER があればそちらが優先）"""
        if name and not os.environ.get("AI_PROVIDER"):
            self.order = order(name)

    def _chat(self, system: str, user: str, max_tokens: int = 8000) -> dict | None:
        """選んだ AI から順に試す。呼べない（キーなし・届かない・上限・サーバーのエラー）ときは次の AI へ。
        応答はあっても使えない（JSON でない等）ときも、次の AI で1回だけ試す。"""
        system = for_domain(system)
        fail = ""
        for name in self.order:
            if name in self.down:
                if self.down[name] == "http429" and self.nfail.get(name, 0) < self.FAIL_STOP \
                        and time.time() - self.down_at.get(name, 0) > 60:
                    del self.down[name]          # 回数の上限（1分あたり）は待てば戻るので、1分後にまた試す
                else:
                    continue
            r = self._chat_one(name, self.pv[name], system, user, max_tokens)
            if r is not None:
                self.used[name] = self.used.get(name, 0) + 1
                return r
            if self.last_fail in ("network", "http") or self.last_fail.startswith("http"):
                if self.last_fail not in ("http400", "http413"):      # 入力が大きすぎる等は、この依頼だけの問題
                    self.nfail[name] = self.nfail.get(name, 0) + 1
                    self.down[name] = self.last_fail
                    self.down_at[name] = time.time()
                    nxt = next((n for n in self.order if n not in self.down), "")
                    stop = self.nfail[name] >= self.FAIL_STOP
                    print(f"  [AI] {NAMES[name]} を呼べません（{self.last_fail}）"
                          + ("。2回呼べなかったので、この publish では以後呼びません" if stop else "")
                          + (f"→ {NAMES[nxt]} に切り替えます" if nxt else ""))
            fail = fail or self.last_fail
        self.last_fail = fail or self.last_fail
        return None

    def _chat_one(self, name: str, pv: dict, system: str, user: str, max_tokens: int = 8000) -> dict | None:
        """JSON で返させる。通信エラーだけ再試行し、応答が空・打ち切り・JSONでないときは同じ依頼を繰り返さない
        （同じ結果になりやすく、トークンだけ消費するため）。理由は self.last_fail に入る。"""
        self.last_fail = ""
        if pv.get("no_system"):     # Shaar は system を無視する → user の先頭に入れる。JSON 指定も効かないので文で頼む
            msgs = [{"role": "user", "content": f"【指示】\n{system}\n\n必ず JSON だけを出力してください。\n\n{user}"}]
        else:
            msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        req_body = {"model": pv["model"], "messages": msgs, "temperature": 0.2, "max_tokens": max_tokens}
        if not pv.get("no_system"):
            req_body["response_format"] = {"type": "json_object"}
        if "gpt-oss" in pv["model"]:
            req_body["reasoning_effort"] = "low"
            req_body["max_tokens"] = min(max_tokens + 2000, 32000)
        body = json.dumps(req_body).encode("utf-8")
        grown = False   # 空・思考だけで終わったときの再試行は1回だけ（出力上限を増やして）
        for attempt in range(4):
            req = urllib.request.Request(pv["url"], data=body, headers={
                "Content-Type": "application/json", "Authorization": f"Bearer {pv['key']}",
                "User-Agent": "med-quiz-publish/1.0"})
            try:
                self.calls += 1
                with (_DIRECT.open if pv.get("direct") else urllib.request.urlopen)(req, timeout=pv.get("timeout", 240)) as r:
                    raw = r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                msg = e.read().decode("utf-8", "ignore")[:300]
                print(f"  [AI] {NAMES[name]} HTTP {e.code}: {msg}")
                # 429 は少し待って1回だけ（Groq の無料枠の上限・Shaar の同時呼び出し）。続くなら次の AI へ
                if e.code in (429, 500, 502, 503, 504) and attempt < (1 if e.code == 429 else 2):
                    try:
                        wait = min(float(e.headers.get("retry-after") or 0), 20)
                    except ValueError:
                        wait = 0
                    time.sleep(wait or 3 * (attempt + 1))
                    continue
                self.last_fail = f"http{e.code}"
                return None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                print(f"  [AI] {NAMES[name]} 通信エラー（{attempt + 1}/2）: {e}")
                if attempt >= 1 or pv.get("direct"):    # Shaar に届かない（Tailscale・サーバー停止）ならすぐ次へ
                    self.last_fail = "network"
                    return None
                time.sleep(3)
                continue
            try:
                data = json.loads(raw)
                ch = data["choices"][0]
                msg = ch.get("message") or {}
                txt = (msg.get("content") or "").strip()
                finish = ch.get("finish_reason", "")
            except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                txt, finish, msg = "", "", {}
            u = (data.get("usage") or {}) if isinstance(data, dict) else {}
            self.tokens_out = getattr(self, "tokens_out", 0) + int(u.get("completion_tokens") or 0)
            txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt)
            if txt:
                try:
                    return json.loads(txt)
                except json.JSONDecodeError:
                    i, j = txt.find("{"), txt.rfind("}")
                    if 0 <= i < j:
                        try:
                            return json.loads(txt[i:j + 1])
                        except json.JSONDecodeError:
                            pass
            # ここに来たら「応答はあったが使えない」— 理由を残して諦める
            if finish == "length":
                self.last_fail = "length"
                why = "出力が上限で打ち切られました"
            elif not txt and msg.get("reasoning_content"):
                self.last_fail = "thinking"
                why = "思考（reasoning）だけで本文が空でした。DEEPSEEK_MODEL を非思考モデルにすると直る可能性があります"
            elif not txt:
                self.last_fail = "empty"
                why = "本文が空でした"
            else:
                self.last_fail = "badjson"
                why = "JSON として読めませんでした"
            print(f"  [AI] 応答を使えません（{why}）")
            if self.last_fail in ("empty", "thinking") and not grown:
                # 思考で出力枠を使い切ると本文が空になる。上限を増やして1回だけやり直す
                grown = True
                body = json.dumps({**json.loads(body), "max_tokens": min(int(max_tokens * 1.75), 16000), "temperature": 0.3}).encode("utf-8")
                print("  [AI] 出力上限を増やして1回だけ再試行します")
                continue
            try:
                (self.cache_path.parent / "ai_last_bad.json").write_text(raw[:20000], "utf-8")
            except OSError:
                pass
            return None
        self.last_fail = "network"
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

    FAIL_LIMIT = 2   # 同じ問題（同じセル内容）で AI が続けて失敗したら、セルが変わるまで呼ばない

    def fix_questions(self, qs: list[Question], fill_expl: bool = True) -> dict:
        """失敗した問題をまとめて補修。戻り値: 統計"""
        stats = {"fixed": 0, "failed": 0, "cached": 0, "gave_up": 0}
        todo = []
        self.fixlog = getattr(self, "fixlog", [])
        self.skipped_failed = []
        retry = os.environ.get("AI_RETRY_FAILED", "") == "1"
        for q in qs:
            k = "fix:" + sha(json.dumps(q.raw, ensure_ascii=False, sort_keys=True), q.kind, n=16)
            if k in self.cache:
                self.cache_hits += 1
                stats["cached"] += 1
                self._apply_fix(q, self.cache[k])
                self.fixlog.append((k, q, self.cache[k]))
            elif not retry and (self.cache.get("fail:" + k) or {}).get("n", 0) >= self.FAIL_LIMIT:
                stats["gave_up"] += 1
                self.skipped_failed.append(q)
            else:
                todo.append((k, q))
        if not self.enabled or not todo:
            return stats
        print(f"  [AI] 補修 {len(todo)} 問")
        # 失敗したバッチは半分に割って再挑戦（出力の打ち切り対策）。1問でも失敗したら記録して次回以降は見送る
        queue = [todo[i:i + self.batch] for i in range(0, len(todo), self.batch)]
        while queue:
            chunk = queue.pop(0)
            payload = [{"key": k, "issues": q.issues, "cells": q.raw} for k, q in chunk]
            res = self._chat(self.FIX_SYSTEM, json.dumps({"items": payload}, ensure_ascii=False))
            items = {it.get("key"): it for it in (res or {}).get("items", []) if isinstance(it, dict)}
            missing = []
            for k, q in chunk:
                it = items.get(k)
                if it is None:
                    missing.append((k, q))
                    continue
                self.cache[k] = it
                self.cache.pop("fail:" + k, None)
                self._apply_fix(q, it)
                self.fixlog.append((k, q, it))
                stats["fixed"] += 1
            if missing and len(missing) > 1 and (res is None or len(missing) < len(chunk)) and self.last_fail != "network" \
                    and not self.last_fail.startswith("http"):
                h = len(missing) // 2
                queue[:0] = [missing[:h], missing[h:]]
                if self.last_fail == "length" and len(chunk) > 1:
                    # 打ち切られる大きさなら、残りのバッチも小さくしてから送る（無駄な呼び出しを減らす）
                    size = max(1, len(chunk) // 2)
                    rest = [x for c in queue for x in c]
                    queue = [rest[i:i + size] for i in range(0, len(rest), size)]
                    self.batch = size
            else:
                for k, q in missing:
                    f = self.cache.get("fail:" + k) or {"n": 0}
                    if self.last_fail != "network":   # 通信エラーは問題のせいではないので数えない
                        f = {"n": f["n"] + 1, "why": self.last_fail or "no_item", "at": time.strftime("%Y-%m-%d")}
                        self.cache["fail:" + k] = f
                    stats["failed"] += 1
            self.save()
        return stats

    @staticmethod
    def _apply_fix(q: Question, it: dict):
        if not it or not it.get("ok", False):
            q.issues = list(set(q.issues) | {"ai_gave_up"})
            q.fixed_by = "ai_failed"
            return
        backup = (q.kind, q.stem, q.options, q.answer, q.explanation, q.hint)
        if set(q.issues) and set(q.issues) <= EXPL_ONLY and q.options and q.answer:
            # 解説が足りないだけの問題（選択肢と正解はルールで読めている）は、AI が形を変えてきても形は変えない。
            # 選択肢と正解が同じなら AI の結果をそのまま使い、違えば選択肢ごとの解説だけをもらう — AI補修メモ 2026-12-20
            nz = lambda x: re.sub(r"[\s。．、,]", "", str(x or ""))  # noqa: E731
            same = (not it.get("written")
                    and [(str(o.get("id", "")).strip(), nz(o.get("text"))) for o in it.get("options", []) if isinstance(o, dict)]
                    == [(o.id, nz(o.text)) for o in q.options]
                    and sorted(str(a).strip() for a in it.get("answer", [])) == sorted(q.answer))
            if not same:
                got = {(str(o.get("id", "")).strip(), nz(o.get("text"))): str(o.get("expl", "") or "").strip()
                       for o in it.get("options", []) if isinstance(o, dict)}
                filled = 0
                for o in q.options:
                    e = got.get((o.id, nz(o.text)), "")
                    if e and not o.expl:
                        o.expl = e
                        filled += 1
                q.issues = validate(q)
                q.fixed_by = "ai" if filled else (q.fixed_by or "rule")
                return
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
