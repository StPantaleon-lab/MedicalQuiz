"""監視している Google スプレッドシートから、問題・解答解説を取り込む。

- 監視先と「シートの分野 → このサイトの分野」の対応は、サイトの設定画面の奥「スプレッドシート監視」で決める
  （Worker の cfg:watch に保存。publish のたびにここで読む）。
- スプレッドシートは「リンクを知っている全員が閲覧可」にしておく（xlsx 形式で書き出して読む）。
- 列は見出しの名前で探すので、列の順番が違っても読める（問題文／選択肢／解答解説／問題番号／分野／図／URL）。
- 図は「図」列の URL から取ってきて、問題の画像として付ける（Worker の KV に置き、ログインした人だけが見られる）。
- 手元の xlsx のパスを監視先に書いても動く（動作確認用）。

使い方（publish.sh から自動で呼ばれる）:
  python tools/sheetwatch.py --check   変更のあるシートの数だけ表示（cron の --if-pending 用）
"""
from __future__ import annotations

import hashlib
import json
import re
import os
import sys
import urllib.request
from pathlib import Path

from contrib import Batch
from notebook import Option, Question

UA = {"User-Agent": "Mozilla/5.0 med-quiz-sheetwatch/1.0"}
HEAD = {"stem": "問題文", "options": "選択肢", "expl": "解答解説", "num": "問題番号", "field": "分野", "fig": "図", "url": "URL"}
_built: list[tuple[Path, str]] = []   # この回に読んだシート（ビルドが終わったら「取り込み済み」に印を付ける）


# ---------------------------------------------------------------- 取得
def sheet_id(url: str) -> str:
    m = re.search(r"/spreadsheets/d/([-\w]{20,})", url) or re.search(r"[?&]id=([-\w]{20,})", url)
    return m.group(1) if m else hashlib.sha1(url.encode()).hexdigest()[:20]


def fetch_sheet(url: str, cache: Path) -> tuple[Path | None, str]:
    """→ (xlsx のパス, エラー文)。取れなかったときは前回の控えがあればそれを返す。"""
    cache.mkdir(parents=True, exist_ok=True)
    sid = sheet_id(url)
    dest = cache / f"{sid}.xlsx"
    if Path(url).is_file():
        return Path(url), ""
    try:
        req = urllib.request.Request(f"https://docs.google.com/spreadsheets/d/{sid}/export?format=xlsx", headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
        if data[:2] != b"PK":
            raise RuntimeError("xlsx ではなくログイン画面などが返ってきました。共有設定を「リンクを知っている全員が閲覧可」にしてください")
        dest.write_bytes(data)
        return dest, ""
    except Exception as e:  # noqa: BLE001
        return (dest if dest.exists() else None), f"取得できませんでした: {e}"


def file_hash(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest()


def _built_mark(cache: Path, sid: str) -> Path:
    return cache / f"{sid}.built"


def check_changed(cfg: dict, cache: Path) -> int:
    """前回ビルドしたときから変わったものの数（シートの中身、または対応付けの設定）。取れなかったシートは数えない。"""
    n = 0
    if cfg.get("sheets"):
        m = cache / "cfg.at"
        if not m.exists() or m.read_text().strip() != str(cfg.get("at", 0)):
            n += 1
    for s in cfg.get("sheets") or []:
        p, err = fetch_sheet(s["url"], cache)
        if p is None or err:
            continue
        m = _built_mark(cache, sheet_id(s["url"]))
        if not m.exists() or m.read_text().strip() != file_hash(p):
            n += 1
    return n


def mark_built(cache: Path, cfg: dict | None = None):
    cache.mkdir(parents=True, exist_ok=True)
    if cfg is not None:
        (cache / "cfg.at").write_text(str(cfg.get("at", 0)))
    for p, h in _built:
        _built_mark(cache, p.stem).write_text(h)
    _built.clear()


# ---------------------------------------------------------------- 解析
def _cell_url(c) -> str:
    v = str(c.value).strip() if c.value is not None else ""
    if v.startswith("http"):
        return v
    return c.hyperlink.target if c.hyperlink and c.hyperlink.target else ""


def parse_options(text: str) -> list[Option]:
    opts: list[Option] = []
    for ln in (text or "").splitlines():
        m = re.match(r"^\s*([A-Za-z])\s*[.．)）]\s*(.*)$", ln)
        if m and (not opts or m.group(1).upper() > opts[-1].id.upper()):
            opts.append(Option(m.group(1).lower(), m.group(2).strip()))
        elif opts and ln.strip():
            opts[-1].text += "\n" + ln.strip()
    return opts


_MARK = re.compile(r"^\s*([○×〇✕✗])\s*([A-Za-z])(?![，,、\w])\s*(.*)$")
_SUMMARY = re.compile(r"^\s*(?:[○×〇✕✗]\s*[A-Za-z]\s*[，,、]?\s*)+$")
_ANS = re.compile(r"^\s*正解\s*[:：]?\s*([A-Za-z](?:\s*[,、，・/]\s*[A-Za-z])*)\s*$")


def parse_expl(text: str, opts: list[Option]) -> tuple[list[str], str, dict]:
    """解答解説のセルを 正解・全体の解説・選択肢ごとの解説 に分ける。
    形式1: 「×A，×B，…，○F」の一覧 → 「A：選択肢名」の並び → 解説 → 「正解 F」
    形式2: 「×A 選択肢」→ その解説 … を選択肢ごとに繰り返す → 「正解 D」→ 「ポイント：…」"""
    names = {o.id: re.sub(r"\s+", "", o.text) for o in opts}
    answer: list[str] = []
    summary_ok: list[str] = []
    general: list[str] = []
    per: dict[str, list[str]] = {}
    cur = None
    for ln in (text or "").splitlines():
        s = ln.rstrip()
        if not s.strip() or s.strip() in ("選択肢考察：", "選択肢考察:"):
            continue
        m = _ANS.match(s)
        if m:
            answer = [x.lower() for x in re.findall(r"[A-Za-z]", m.group(1))]
            cur = None
            continue
        if _SUMMARY.match(s):
            summary_ok = [x.lower() for mk, x in re.findall(r"([○〇])\s*([A-Za-z])", s)]
            cur = None
            continue
        nm = re.match(r"^\s*([A-Za-z])\s*[：:]\s*(.*)$", s)
        if nm and names.get(nm.group(1).lower()) == re.sub(r"\s+", "", nm.group(2)):
            continue                        # 「A：アセチル化」のような選択肢の言い直し
        m = _MARK.match(s)
        if m and m.group(2).lower() in names:
            cur = m.group(2).lower()
            per.setdefault(cur, [])
            continue                        # 見出し行（選択肢の文の繰り返し）は捨てる
        if re.match(r"^\s*ポイント\s*[：:]", s):
            cur = None
        if re.match(r"^\s*ポイント\s*[：:]\s*$", s):
            continue
        (per[cur] if cur else general).append(re.sub(r"^\s*ポイント\s*[：:]\s*", "", s).strip())
    return (answer or summary_ok), "\n".join(general).strip(), {k: "\n".join(v).strip() for k, v in per.items() if v}


def _download(url: str, cache: Path) -> bytes | None:
    f = cache / ("img_" + hashlib.sha1(url.encode()).hexdigest()[:20])
    if f.exists() and f.stat().st_size > 0:
        return f.read_bytes()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
            data = r.read()
        if len(data) < 200:
            return None
        f.write_bytes(data)
        return data
    except Exception:  # noqa: BLE001
        return None


def read_sheet(path: Path, cache: Path):
    """→ (questions, 統計 dict)。シート名は問わず、見出しに「問題文」「選択肢」がある表を読む。"""
    import openpyxl
    wb = openpyxl.load_workbook(path)
    rows: dict[str, dict] = {}
    st = {"rows": 0, "no_answer": 0, "skipped": 0, "fig_fail": []}
    for ws in wb:
        head = {str(c.value).strip(): c.column for c in ws[1] if c.value}
        if HEAD["stem"] not in head or HEAD["options"] not in head:
            continue
        col = {k: head.get(v) for k, v in HEAD.items()}
        for r in range(2, ws.max_row + 1):
            g = lambda k: (ws.cell(r, col[k]).value if col[k] else None)  # noqa: E731
            stem = str(g("stem") or "").strip()
            options = str(g("options") or "")
            if not stem or not options.strip():
                st["skipped"] += 1          # 「演習TOP」のように問題でない行
                continue
            st["rows"] += 1
            num = re.search(r"\d{5,}", str(g("num") or ""))
            key = num.group(0) if num else hashlib.sha1((stem + options).encode()).hexdigest()[:12]
            expl = str(g("expl") or "")
            fig = ""
            if col["fig"]:
                fig = "\n".join(u for u in (_cell_url(ws.cell(r, col["fig"])),) if u)
            fld = str(g("field") or "").strip()
            cand = {"stem": stem, "options": options, "expl": expl, "fig": fig, "field": fld, "key": key}
            old = rows.get(key)
            if old is None or len(cand["expl"]) + len(cand["fig"]) > len(old["expl"]) + len(old["fig"]):
                if old and not cand["field"]:
                    cand["field"] = old["field"]
                rows[key] = cand
    qs = []
    for key, c in rows.items():
        opts = parse_options(c["options"])
        ans, general, per = parse_expl(c["expl"], opts)
        if not c["expl"].strip():
            st["no_answer"] += 1            # まだ解答解説が表示されていない（解答前に保存された）行
            continue
        for o in opts:
            o.expl = per.get(o.id, "")
        parts = [x.strip() for x in c["field"].split("\n") if x.strip()]
        major, minor = (parts[0], parts[1]) if len(parts) > 1 else ((parts[0], "") if parts else ("", ""))
        grp = f"CBT {minor or major}".strip()
        q = Question(id=f"CBT-{key}", subject="", kind="cbt", unit=minor or major or "CBT", topic=major,
                     source=f"CBT 問題番号 {key}", label=f"CBT {key}", stem=c["stem"], options=opts, answer=ans,
                     explanation=general, note="", keys=[[grp, int(key) if key.isdigit() else 0, ""]])
        q.field_key = "/".join(parts)       # 対応付けに使う（例: 基礎医学/細胞生物学）
        imgs = []
        for u in [x for x in c["fig"].splitlines() if x.startswith("http")]:
            data = _download(u, cache)
            if data:
                imgs.append((data, ""))
            else:
                st["fig_fail"].append(f"{key}: {u[:70]}")
        if imgs:
            q._imgs = imgs
            q.flags = ["画像"]
        qs.append(q)
    return qs, st


# ---------------------------------------------------------------- 対応付け
def resolve(field_key: str, cfg: dict) -> str:
    """シートの分野 → 入れる分野。細かい順（基礎医学/細胞生物学 → 基礎医学 → 既定）。"""
    mp = cfg.get("map") or {}
    parts = [x for x in field_key.split("/") if x]
    for i in range(len(parts), 0, -1):
        t = mp.get("/".join(parts[:i]))
        if t:
            return t
    return cfg.get("dflt") or "CBT"


def collect(cfg: dict, cache: Path, owner: str):
    """→ (Batch のリスト, 見つかった分野 {key: 問題数}, シートごとの状態)。"""
    batches, found, status = [], {}, []
    wc = cache / "watch"
    for s in cfg.get("sheets") or []:
        sid = sheet_id(s["url"])
        stt = {"id": sid, "name": s.get("name") or sid[:8], "ok": True, "msg": ""}
        status.append(stt)
        p, err = fetch_sheet(s["url"], wc)
        if err:
            stt["ok"], stt["msg"] = p is not None, err + ("（前回の控えを使います）" if p else "")
        if p is None:
            continue
        try:
            qs, info = read_sheet(p, wc)
        except Exception as e:  # noqa: BLE001
            stt["ok"], stt["msg"] = False, f"読めませんでした: {e}"
            continue
        _built.append((p, file_hash(p)))
        by_subject: dict[str, list] = {}
        for q in qs:
            found[q.field_key or "（分野なし）"] = found.get(q.field_key or "（分野なし）", 0) + 1
            q.subject = resolve(q.field_key, cfg)      # 入れ先の分野（空だとサイトで回答後の表示が止まる）
            by_subject.setdefault(q.subject, []).append(q)
        notes = [f"{info['rows']} 問を読み取り"]
        if info["no_answer"]:
            notes.append(f"解答解説がまだ無い {info['no_answer']} 問は見送り")
        if info["fig_fail"]:
            notes.append(f"図を取得できなかった {len(info['fig_fail'])} 問（{info['fig_fail'][0]} ほか）")
        stt["msg"] = (stt["msg"] + " / " if stt["msg"] else "") + "・".join(notes)
        for subj, items in by_subject.items():
            bt = Batch(id=f"w{sid[:10]}-{hashlib.sha1(subj.encode()).hexdigest()[:6]}", user=s.get("by") or owner,
                       subject=subj, status="active", at=1, files=[], paths=[p])
            bt.qs = items
            bt.watch = True
            batches.append(bt)
    return batches, found, status


if __name__ == "__main__":
    # python tools/sheetwatch.py --check  （環境変数 WORKER_URL / WORKER_ADMIN_TOKEN を使う）
    import os
    from remote import Remote
    if "--check" in sys.argv:
        rem = Remote(os.environ.get("WORKER_URL", ""), os.environ.get("WORKER_ADMIN_TOKEN", ""))
        cfg = rem.watch_get() if rem.enabled else {}
        print(check_changed(cfg, Path(__file__).resolve().parent.parent / ".cache" / "watch"))
