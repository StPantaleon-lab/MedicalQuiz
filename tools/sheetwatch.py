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

import netfix  # noqa: F401,E402  名前解決（DNS）の一時的な失敗に強くする
import hashlib
import json
import re
import unicodedata
import os
import sys
import time
import urllib.request
from pathlib import Path

from contrib import Batch
from notebook import Option, Question

UA = {"User-Agent": "Mozilla/5.0 med-quiz-sheetwatch/1.0"}
HEAD = {"stem": "問題文", "options": "選択肢", "expl": "解答解説", "num": "問題番号", "field": "分野", "fig": "図", "url": "URL"}
_built: list[tuple[str, str]] = []   # この回に読んだシート（ビルドが終わったら「取り込み済み」に印を付ける）


# ---------------------------------------------------------------- 取得
def sheet_id(url: str) -> str:
    m = re.search(r"/spreadsheets/d/([-\w]{20,})", url) or re.search(r"[?&]id=([-\w]{20,})", url)
    return m.group(1) if m else hashlib.sha1(url.encode()).hexdigest()[:20]


def sheet_gid(url: str) -> str:
    """URL の gid（ブックの中のどのシートか）。無ければ ""（ブック全体を読む）。"""
    m = re.search(r"[#?&]gid=(\d+)", url)
    return m.group(1) if m else ""


def entry_key(s: dict) -> str:
    """監視先1件の識別子。同じブックの別シート（gid だけ違うリンク）を別のものとして扱う。"""
    g = sheet_gid(s["url"])
    return sheet_id(s["url"]) + (f"_g{g}" if g else "")


KOKUSHI_RE = re.compile(r"kokushi|国試|国家試験", re.I)


def entry_kind(s: dict, title: str = "") -> str:
    """監視先の種別。名前かシート名に「kokushi」「国試」「国家試験」があれば国試過去問、ほかは CBT 過去問。"""
    return "kokushi" if KOKUSHI_RE.search((s.get("name") or "") + " " + (title or "")) else "cbt"


_fetched: dict[str, tuple] = {}


def fetch_sheet(url: str, cache: Path) -> tuple[Path | None, str]:
    """→ (xlsx のパス, エラー文)。取れなかったときは前回の控えがあればそれを返す。"""
    cache.mkdir(parents=True, exist_ok=True)
    sid = sheet_id(url)
    dest = cache / f"{sid}.xlsx"
    if Path(url).is_file():
        return Path(url), ""
    if sid in _fetched:                     # 同じブックの別シートを監視しているときは1回だけ取る
        return _fetched[sid]
    _fetched[sid] = _fetch(sid, dest)
    return _fetched[sid]


def _fetch(sid: str, dest: Path) -> tuple[Path | None, str]:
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


def _csv_rows(sid: str, gid: str, n: int = 8) -> list[list[str]]:
    import csv
    import io
    req = urllib.request.Request(f"https://docs.google.com/spreadsheets/d/{sid}/export?format=csv&gid={gid}", headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r:
        txt = r.read().decode("utf-8", "replace")
    if txt.lstrip().startswith("<"):
        raise RuntimeError("CSV ではなく HTML が返りました（共有設定を確認してください）")
    rows = []
    for row in csv.reader(io.StringIO(txt)):
        if any(c.strip() for c in row):
            rows.append([c.strip() for c in row])
        if len(rows) >= n:
            break
    return rows


def _norm(v) -> str:
    s = re.sub(r"\s+", "", str(v if v is not None else ""))
    if s.startswith("="):            # 数式（HYPERLINK・IMAGE など）は CSV では表示文字になるので比べない
        return ""
    s = s.replace(",", "")
    return s[:-2] if re.fullmatch(r"-?\d+\.0", s) else s


def _same_title(a: str, b: str) -> bool:
    def f(x):
        return re.sub(r"[\s_\-・]+", "", unicodedata.normalize("NFKC", x or "")).lower()
    return bool(f(a)) and f(a) == f(b)


def resolve_titles(sheets: list[dict], cache: Path) -> dict[int, tuple[str, str]]:
    """同じブックの別シートを gid で監視しているとき、監視先ごとに読むシートを決める → {番号: (シート名, 決め方)}。
    1) 監視先の名前とシート名が同じ 2) 「kokushi／国試」の名前どうし 3) gid のシートを CSV で取り、中身が一番合うシート。
    決まらない CBT の監視先は、ほかの監視先が読むシートを除いた残り全部を読む（以前の動き）。"""
    import openpyxl
    out: dict[int, tuple[str, str]] = {}
    books: dict[str, list[int]] = {}
    for i, s in enumerate(sheets):
        if sheet_gid(s["url"]):
            books.setdefault(sheet_id(s["url"]), []).append(i)
    for sid, idx in books.items():
        p, _ = fetch_sheet(sheets[idx[0]]["url"], cache)
        if p is None:
            continue
        wb = openpyxl.load_workbook(p, read_only=True)
        titles = list(wb.sheetnames)
        sample = {}
        for ws in wb.worksheets:
            cells = set()
            for k, row in enumerate(ws.iter_rows(values_only=True)):
                if k > 40:
                    break
                cells |= {_norm(c) for c in row if _norm(c)}
            sample[ws.title] = cells
        wb.close()
        memo = cache / f"{sid}.gids.json"
        known = json.loads(memo.read_text()) if memo.exists() else {}
        taken: set[str] = set()
        for i in idx:                     # 1) 名前が同じ
            t = next((t for t in titles if _same_title(t, sheets[i].get("name", ""))), "")
            if t and t not in taken:
                out[i] = (t, "名前")
                taken.add(t)
        for i in idx:                     # 2) 国試どうし
            if i in out or entry_kind(sheets[i]) != "kokushi":
                continue
            c = [t for t in titles if KOKUSHI_RE.search(t) and t not in taken]
            if len(c) == 1:
                out[i] = (c[0], "名前（国試）")
                taken.add(c[0])
        for i in idx:                     # 3) gid の中身
            if i in out:
                continue
            g = sheet_gid(sheets[i]["url"])
            if known.get(g) in titles and known[g] not in taken:
                out[i] = (known[g], "gid")
                taken.add(known[g])
                continue
            if g == "0" and len(titles) == 1:
                out[i] = (titles[0], "gid")
                continue
            try:
                rows = _csv_rows(sid, g)
            except Exception as e:  # noqa: BLE001
                print(f"  監視シート「{sheets[i].get('name', '')}」: gid={g} のシートを確認できませんでした（{e}）")
                continue
            want = {_norm(c) for r in rows[1:] for c in r if _norm(c)} or {_norm(c) for r in rows for c in r if _norm(c)}
            score = sorted(((len(want & sample[t]) / max(1, len(want)), t) for t in titles if t not in taken), reverse=True)
            if score and score[0][0] >= 0.3 and (len(score) == 1 or score[0][0] - score[1][0] >= 0.1):
                out[i] = (score[0][1], "gid")
                taken.add(score[0][1])
                known[g] = score[0][1]
                memo.write_text(json.dumps(known, ensure_ascii=False))
            else:
                print(f"  監視シート「{sheets[i].get('name', '')}」: gid={g} のシートを中身で決められませんでした（一致度 "
                      + "、".join(f"{t} {v:.0%}" for v, t in score[:3]) + "）")
    return out


def file_hash(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest()


def _built_mark(cache: Path, key: str) -> Path:
    return cache / f"{key}.built"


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
        m = _built_mark(cache, entry_key(s))
        if not m.exists() or m.read_text().strip() != file_hash(p):
            n += 1
    return n


def mark_built(cache: Path, cfg: dict | None = None):
    cache.mkdir(parents=True, exist_ok=True)
    if cfg is not None:
        (cache / "cfg.at").write_text(str(cfg.get("at", 0)))
    for key, h in _built:
        _built_mark(cache, key).write_text(h)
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


def read_sheet(path: Path, cache: Path, only: str = "", kind: str = "cbt", exclude=()):
    """中身・読み方・このプログラムが前回と同じなら、前回読んだ結果を使う（openpyxl で大きな表を読むのに時間がかかるため）"""
    import pickle
    key = hashlib.sha1(json.dumps([file_hash(path), only, kind, sorted(exclude), hashlib.sha1(Path(__file__).read_bytes()).hexdigest()],
                                  ensure_ascii=False).encode()).hexdigest()[:20]
    pc = cache / f"parsed_{key}.pkl"
    try:
        return pickle.loads(pc.read_bytes())
    except Exception:  # noqa: BLE001
        pass
    qs, info = _read_sheet(path, cache, only, kind, exclude)
    try:
        for old in cache.glob("parsed_*.pkl"):   # 古い控えは消す（同じ表の分だけ残すと増えるので、7日より古いもの）
            if old != pc and time.time() - old.stat().st_mtime > 7 * 86400:
                old.unlink()
        if not info.get("fig_fail"):   # 図が取れなかった問題があるときは控えない（次回また取りにいく）
            pc.write_bytes(pickle.dumps((qs, info)))
    except Exception:  # noqa: BLE001
        pass
    return qs, info


def _read_sheet(path: Path, cache: Path, only: str = "", kind: str = "cbt", exclude=()):
    """→ (questions, 統計 dict)。見出しに「問題文」「選択肢」がある表を読む。
    only: このシートだけ読む（gid で決めたシート名）。exclude: 読まないシート（同じブックの別の監視先が読むシート）。"""
    import openpyxl
    wb = openpyxl.load_workbook(path)
    rows: dict[str, dict] = {}
    st = {"rows": 0, "no_answer": 0, "skipped": 0, "fig_fail": [], "sheets": []}
    for ws in wb:
        if (only and ws.title != only) or (not only and ws.title in exclude):
            continue
        head = {str(c.value).strip(): c.column for c in ws[1] if c.value}
        if HEAD["stem"] not in head or HEAD["options"] not in head:
            continue
        col = {k: head.get(v) for k, v in HEAD.items()}
        st["sheets"].append(ws.title)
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
        tag, pre = ("国試", "KOK") if kind == "kokushi" else ("CBT", "CBT")
        grp = f"{tag} {minor or major}".strip()
        q = Question(id=f"{pre}-{key}", subject="", kind=kind, unit=minor or major or tag, topic=major,
                     source=f"{tag} 問題番号 {key}", label=f"{tag} {key}", stem=c["stem"], options=opts, answer=ans,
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
def resolve(field_key: str, cfg: dict, kind: str = "cbt") -> str:
    """シートの分野 → 入れる分野。細かい順（基礎医学/細胞生物学 → 基礎医学 → 既定）。
    対応付けが無い国試過去問は「国試」に入れる（CBT の既定とは分ける）。"""
    mp = cfg.get("map") or {}
    parts = [x for x in field_key.split("/") if x]
    for i in range(len(parts), 0, -1):
        t = mp.get("/".join(parts[:i]))
        if t:
            return t
    if kind == "kokushi":
        return cfg.get("dflt_kokushi") or "国試"
    return cfg.get("dflt") or "CBT"


def collect(cfg: dict, cache: Path, owner: str):
    """→ (Batch のリスト, 見つかった分野 {key: 問題数}, シートごとの状態)。"""
    batches, found, status = [], {}, []
    wc = cache / "watch"
    sheets = cfg.get("sheets") or []
    # 同じブックの別シートを gid で監視している場合、監視先ごとに読むシートを決める
    titles = {i: t for i, (t, _) in resolve_titles(sheets, wc).items()}
    for i, s in enumerate(sheets):
        sid, key = sheet_id(s["url"]), entry_key(s)
        stt = {"id": key, "name": s.get("name") or sid[:8], "ok": True, "msg": ""}
        status.append(stt)
        p, err = fetch_sheet(s["url"], wc)
        if err:
            stt["ok"], stt["msg"] = p is not None, err + ("（前回の控えを使います）" if p else "")
        if p is None:
            continue
        only = titles.get(i, "")
        if sheet_gid(s["url"]) and not only and entry_kind(s) == "kokushi":
            stt["ok"] = False
            stt["msg"] = (stt["msg"] + " / " if stt["msg"] else "") + (
                f"リンクの gid={sheet_gid(s['url'])} がどのシートか決められませんでした。監視先の名前をシート名と同じにしてください")
            print(f"  監視シート「{stt['name']}」: {stt['msg']}")
            continue
        excl = {t for j, t in titles.items() if t and j != i and sheet_id(sheets[j]["url"]) == sid}
        kind = entry_kind(s, only)
        try:
            qs, info = read_sheet(p, wc, only=only, kind=kind, exclude=excl)
        except Exception as e:  # noqa: BLE001
            stt["ok"], stt["msg"] = False, f"読めませんでした: {e}"
            continue
        _built.append((key, file_hash(p)))
        by_subject: dict[str, list] = {}
        for q in qs:
            if kind == "kokushi":          # 国試の分野は CBT と別に対応付ける（「国試/大分野/小分野」）
                q.field_key = "国試/" + (q.field_key or "（分野なし）")
            found[q.field_key or "（分野なし）"] = found.get(q.field_key or "（分野なし）", 0) + 1
            q.subject = resolve(q.field_key, cfg, kind)      # 入れ先の分野（空だとサイトで回答後の表示が止まる）
            by_subject.setdefault(q.subject, []).append(q)
        notes = [f"{'国試過去問' if kind == 'kokushi' else 'CBT過去問'} {info['rows']} 問を読み取り"
                 + (f"（シート「{'」「'.join(info['sheets'])}」）" if info["sheets"] else "（問題文・選択肢の見出しがあるシートがありません）")]
        if info["no_answer"]:
            notes.append(f"解答解説がまだ無い {info['no_answer']} 問は見送り")
        if info["fig_fail"]:
            notes.append(f"図を取得できなかった {len(info['fig_fail'])} 問（{info['fig_fail'][0]} ほか）")
        stt["msg"] = (stt["msg"] + " / " if stt["msg"] else "") + "・".join(notes)
        print(f"  監視シート「{stt['name']}」: " + "・".join(notes) + (f"（読んだシート: {only}）" if only else ""))
        for subj, items in by_subject.items():
            bt = Batch(id=f"w{key[:10]}{key[len(sid):]}-{hashlib.sha1(subj.encode()).hexdigest()[:6]}", user=s.get("by") or owner,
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
        print(check_changed(cfg, Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent) / ".cache" / "watch"))
