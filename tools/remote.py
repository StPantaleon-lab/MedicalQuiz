"""Cloudflare Worker とのやりとり（publish 時）と、AI質問用の文脈テキストの作成。

- export(): サイトで付いた「形式の不備」報告・修正版・AI補足を取ってくる
- push_context(): 科目ごとの学習ノート全文（＋講義スライドの文字）を Worker に置く
- push_access(): サイトのパスワードから作ったアクセス用ハッシュを Worker に登録
"""
from __future__ import annotations

import netfix  # noqa: F401,E402  名前解決（DNS）の一時的な失敗に強くする
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import openpyxl

ACCESS_SALT = b"med-quiz-access-v1"
ACCESS_ITER = 100_000


def access_token(password: str) -> str:
    """ブラウザ側（app.js）と同じ計算。Worker にはこの SHA-256 だけを置く。"""
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), ACCESS_SALT, ACCESS_ITER).hex()


class KVQuota(Exception):
    """Cloudflare の KV の1日の上限（無料プランは書き込み 1,000 回）に達した"""


class Remote:
    def __init__(self, url: str, admin_token: str):
        self.url = (url or "").rstrip("/")
        self.token = admin_token or ""
        self.enabled = bool(self.url and self.token)

    def _req(self, method, path, body=None, ctype="application/json", timeout=60):
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": ctype,
            "User-Agent": "med-quiz-publish/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read().decode("utf-8")
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8")).get("error", "")
            except Exception:  # noqa: BLE001
                msg = ""
            if msg:
                e.msg = f"{e.reason}: {msg}"     # Worker のエラー文（KV の上限など）を見えるように
                if re.search(r"limit exceeded|too many requests|quota", msg, re.I):
                    raise KVQuota(msg) from e
            if e.code == 429:
                raise KVQuota(str(e)) from e
            raise

    def export(self) -> dict:
        if not self.enabled:
            return {}
        try:
            return self._req("GET", "/admin/export")
        except Exception as e:  # noqa: BLE001
            print(f"※ Worker から報告・補足を取得できませんでした: {e}")
            return {}

    def push_access(self, password: str, owner: str | None = None, domain: str = ""):
        if self.enabled:
            h = hashlib.sha256(access_token(password).encode()).hexdigest()
            body = {"access_hash": h, "domain": domain}
            if owner is not None:
                body["owner"] = owner
            self._req("PUT", "/admin/config", body)

    # --- スプレッドシート監視（設定はサイトの設定画面の奥で決める）
    def watch_get(self) -> dict:
        if not self.enabled:
            return {}
        return self._req("GET", "/admin/watch")

    def watch_report(self, found: dict, status: list):
        if self.enabled:
            self._req("POST", "/admin/watch/report", {"found": found, "status": status})

    # --- 汎用の設定・データ置き場（KV cfg:〔名前〕／stext:〔科目〕）
    def put_cfg_json(self, name: str, data):
        if self.enabled:
            import urllib.parse
            self._req("PUT", "/admin/cfg/" + urllib.parse.quote(name, safe="/"), data, timeout=180)

    def put_stext(self, subject: str, rows):
        """全科目検索用の文字を D1 に置く。1つの資料を最大40ページずつにまとめ、Worker にあるものと比べて
        変わったまとまりだけを入れ替える（D1 の書き込みは1日10万行までなので）。→ (追加, 削除) の数"""
        import hashlib
        import urllib.parse
        by_f: dict = {}
        for r in rows:
            by_f.setdefault(str(r["f"]), []).append((int(r.get("p") or 1), str(r.get("t") or "")))
        chunks = {}
        for f, ps in by_f.items():
            ps.sort()
            pages = {p: t for p, t in ps}
            last = max(pages)
            for p0 in range(1, last + 1, 40):
                t = "\f".join(pages.get(p, "") for p in range(p0, min(last, p0 + 39) + 1))
                if not t.replace("\f", "").strip():
                    continue
                cid = hashlib.sha1(f"{subject}|{f}|{p0}|{t}".encode("utf-8")).hexdigest()[:20]
                chunks[cid] = {"cid": cid, "f": f, "p": p0, "t": t}
        path = "/admin/stext2/" + urllib.parse.quote(subject, safe="")
        have = set(self._req("GET", path).get("cids", []))
        add = [c for k, c in chunks.items() if k not in have]
        dele = [k for k in have if k not in chunks]
        for i in range(0, max(len(add), len(dele)), 200):   # 1回の量を抑えて送る
            self._req("POST", path, {"add": add[i:i + 200], "del": dele[i:i + 200]}, timeout=600)
        return len(add), len(dele)

    def put_gloss(self, entries: list):
        """単語帳の seed を D1 に置く。内容が変わったものだけ送る。サイトで直したもの（src=user）は Worker 側で上書きしない
        → (送った数, 消した数)"""
        import hashlib
        have = {r["id"]: r for r in self._req("GET", "/admin/gloss").get("items", [])}
        put, ids = [], set()
        for e in entries:
            h = hashlib.sha1(json.dumps(e, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
            ids.add(e["id"])
            r = have.get(e["id"])
            if r is None or (r.get("src") == "seed" and r.get("h") != h):
                put.append({**e, "h": h})
        dele = [k for k, r in have.items() if r.get("src") == "seed" and k not in ids]
        for i in range(0, max(len(put), len(dele)), 200):
            self._req("POST", "/admin/gloss", {"put": put[i:i + 200], "del": dele[i:i + 200]}, timeout=300)
        return len(put), len(dele)

    def get_cfg_json(self, name: str, default=None):
        if not self.enabled:
            return default
        import urllib.parse
        try:
            r = self._req("GET", "/admin/cfg/" + urllib.parse.quote(name, safe="/"))
            return r.get("value", default)
        except Exception:  # noqa: BLE001
            return default

    # --- サイトから追加されたデータ
    def contrib_list(self) -> list:
        if not self.enabled:
            return []
        return self._req("GET", "/admin/contrib").get("items", [])

    def contrib_file(self, cid: str, n: int, parts: int = 1) -> bytes:
        """大きなファイルは 20MB ずつに分けて保存されているので、つなげて返す。"""
        out = b""
        for k in range(max(1, parts)):
            suffix = f"/{k}" if parts > 1 else ""
            req = urllib.request.Request(f"{self.url}/admin/contrib/{cid}/{n}{suffix}", headers={
                "Authorization": f"Bearer {self.token}", "User-Agent": "med-quiz-publish/1.0"})
            with urllib.request.urlopen(req, timeout=600) as r:
                out += r.read()
        return out

    def contrib_report(self, items: list):
        if self.enabled and items:
            self._req("POST", "/admin/contrib/report", {"items": items})

    def flush_blobs(self):
        """KV の書き込み上限で一時退避された画像・添付を、KV へ正式に移す（上限が戻っていれば全部移る）"""
        if not self.enabled:
            return None
        try:
            return self._req("POST", "/admin/flush", {}, timeout=120)
        except Exception as e:  # 古い Worker など
            return None

    # --- 問題の画像
    def list_imgs(self) -> set:
        if not self.enabled:
            return set()
        return set(self._req("GET", "/admin/imgs").get("ids", []))

    def put_img(self, iid: str, data: bytes, ctype: str):
        self._req("PUT", "/admin/img/" + iid, data, ctype=ctype, timeout=300)

    def add_imgs(self, ids):
        if self.enabled and ids:
            self._req("POST", "/admin/imgs", {"ids": list(ids)})

    def push_context(self, subject: str, text: str):
        if self.enabled:
            self._req("PUT", "/admin/context/" + urllib.request.quote(subject), text.encode("utf-8"),
                      ctype="text/plain; charset=utf-8", timeout=120)

    def list_pdfs(self) -> set:
        if not self.enabled:
            return set()
        return set(self._req("GET", "/admin/pdfs").get("ids", []))

    def pdf_parts(self, size: int) -> int:
        return 1 if size <= 24 * 1024 * 1024 else (size + 20 * 1024 * 1024 - 1) // (20 * 1024 * 1024)

    def pdfs_update(self, add=(), dele=()):
        if self.enabled and (add or dele):
            self._req("POST", "/admin/pdfs", {"add": list(add), "del": list(dele)})

    def put_pdf(self, pid: str, data: bytes, nolist: bool = False):
        """24MB を超えるもの（KV の1値の上限）は 20MB ずつに分けて送る。Worker が表示のときにつなげて返す。"""
        CH = 20 * 1024 * 1024
        if len(data) <= 24 * 1024 * 1024:
            self._req("PUT", "/admin/pdf/" + pid + ("?nolist=1" if nolist else ""), data, ctype="application/pdf", timeout=600)
            return
        n = (len(data) + CH - 1) // CH
        for k in range(n):
            self._req("PUT", f"/admin/pdf/{pid}?parts={n}&part={k}&size={len(data)}" + ("&nolist=1" if nolist else ""), data[k * CH:(k + 1) * CH],
                      ctype="application/pdf", timeout=600)

    def del_pdf(self, pid: str, nolist: bool = False):
        if self.enabled:
            self._req("DELETE", "/admin/pdf/" + pid + ("?nolist=1" if nolist else ""))

    def r2_info(self) -> dict:
        """{"enabled": bool, "max": バイト, "items": [{"id","size"}]}（R2 が無い・古い Worker なら enabled=False）"""
        if not self.enabled:
            return {"enabled": False}
        try:
            return self._req("GET", "/admin/r2")
        except Exception:  # noqa: BLE001
            return {"enabled": False}

    def put_r2(self, pid: str, path, part_mb: int = 50):
        """R2 に分割アップロード（Worker の1リクエストは 100MB まで）。上限を超えるときは Worker が断る。"""
        size = Path(path).stat().st_size
        up = self._req("POST", f"/admin/r2/{pid}?start&size={size}", b"")["upload"]
        parts, ch = [], part_mb * 1048576
        try:
            with open(path, "rb") as f:
                n = 1
                while True:
                    b = f.read(ch)
                    if not b:
                        break
                    r = self._req("PUT", f"/admin/r2/{pid}?upload={urllib.request.quote(up)}&part={n}", b,
                                  ctype="application/octet-stream", timeout=900)
                    parts.append(r)
                    n += 1
            self._req("POST", f"/admin/r2/{pid}?complete={urllib.request.quote(up)}", {"parts": parts})
        except Exception:
            try:
                self._req("POST", f"/admin/r2/{pid}?abort={urllib.request.quote(up)}", b"")
            except Exception:  # noqa: BLE001
                pass
            raise

    def site_list(self):
        """R2 に置いた科目データ {名前: 置いた時刻(ms)}。R2 が使えなければ None"""
        if not self.enabled:
            return None
        try:
            d = self._req("GET", "/admin/site")
        except Exception:  # noqa: BLE001  古い Worker
            return None
        return {x["name"]: x.get("at", 0) for x in d.get("items", [])} if d.get("enabled") else None

    def put_site(self, name: str, data: bytes):
        self._req("PUT", "/admin/site/" + name, data, timeout=600)

    def del_site(self, name: str):
        self._req("DELETE", "/admin/site/" + name)

    def del_r2(self, pid: str):
        if self.enabled:
            self._req("DELETE", "/admin/r2/" + pid)

    def pin_pages(self) -> set:
        """サイトで 📌 されたページ（ファイル ID, ページ）"""
        if not self.enabled:
            return set()
        try:
            return {(f, int(pg)) for f, pg in self._req("GET", "/admin/pinpages").get("pins", [])}
        except Exception:  # noqa: BLE001
            return set()

    def mark_merged(self, ids):
        if self.enabled and ids:
            self._req("POST", "/admin/supplements/merged", {"ids": list(ids)})


# ---------------------------------------------------------------------------
# 文脈テキスト
# ---------------------------------------------------------------------------
def _cell(v) -> str:
    if v is None:
        return ""
    return str(v).replace("\r", "").strip()


def notebook_text(path: Path) -> str:
    """xlsx の全シートを、AI が読める素朴なテキストにする（シート名＋行ごとに「見出し: 値」）。"""
    wb = openpyxl.load_workbook(path, data_only=True)
    out = []
    for ws in wb.worksheets:
        rows = [[_cell(c) for c in r] for r in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if any(r)]
        if not rows:
            continue
        # 見出し行＝埋まっているセルが最も多い先頭5行のうちの1行
        hi = max(range(min(5, len(rows))), key=lambda i: sum(1 for x in rows[i] if x))
        head = rows[hi]
        out.append(f"\n## シート「{ws.title}」")
        for r in rows[:hi]:
            out.append(" ".join(x for x in r if x))
        for r in rows[hi + 1:]:
            cells = [f"{head[j] or f'列{j + 1}'}: {x}" for j, x in enumerate(r) if x and j < len(head)]
            cells += [x for j, x in enumerate(r) if x and j >= len(head)]
            out.append("- " + " ｜ ".join(cells))
    return "\n".join(out)


def slides_text(folder: Path) -> str:
    """講義スライドなどの元ファイル（pdf / txt / md / pptx）から文字を取り出す。"""
    if not folder.is_dir():
        return ""
    parts = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        t = ""
        ext = p.suffix.lower()
        try:
            if ext == ".pdf" and shutil.which("pdftotext"):
                t = subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True, timeout=120).stdout
            elif ext == ".pdf":
                try:
                    import fitz  # type: ignore
                    t = "\n".join(pg.get_text() for pg in fitz.open(p))
                except ImportError:
                    print(f"  ※ {p.name}: pdftotext も PyMuPDF もないため読めません（sudo apt install poppler-utils）")
            elif ext in (".txt", ".md"):
                t = p.read_text("utf-8", errors="ignore")
            elif ext == ".pptx":
                try:
                    from pptx import Presentation  # type: ignore
                    t = "\n".join(sh.text_frame.text for sl in Presentation(p).slides
                                  for sh in sl.shapes if sh.has_text_frame)
                except ImportError:
                    print(f"  ※ {p.name}: python-pptx がないため読めません")
        except Exception as e:  # noqa: BLE001
            print(f"  ※ {p.name}: 読み取り失敗 {e}")
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n{3,}", "\n\n", t).strip()
        if t:
            parts.append(f"\n## 講義資料「{p.relative_to(folder)}」\n{t}")
    return "\n".join(parts)


def norm_for_match(s: str) -> str:
    return re.sub(r"[\s、。，,．.・：:（）()「」『』【】\-ー―]", "", s or "")


# ---------------------------------------------------------------------------
# AI補足の書き出し（本体とは別ファイル）
# ---------------------------------------------------------------------------
def write_supplements(path: Path, subject: str, sups: list, merged: set):
    from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "AI補足"
    head = ["ID", "単元", "対象の問題", "質問", "補足内容", "作成者", "日時", "状態"]
    ws.append(head)
    for s in sups:
        ws.append([s["id"], s.get("unit", ""), s.get("label", "") or s.get("qid", ""), s.get("title", ""),
                   s.get("body", ""), s.get("by", ""), s.get("at_text", ""),
                   "本体に取り込み済" if s["id"] in merged else "未取り込み"])
    thin = Side(style="thin", color="BFBFBF")
    for row in ws.iter_rows():
        for c in row:
            c.font = Font(name="Meiryo UI", size=10, bold=c.row == 1, color="FFFFFF" if c.row == 1 else "000000")
            c.alignment = Alignment(wrap_text=True, vertical="top")
            c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
            if c.row == 1:
                c.fill = PatternFill("solid", fgColor="4472C4")
    for col, w in zip("ABCDEFGH", [7, 8, 22, 30, 70, 10, 16, 14]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


if __name__ == "__main__":   # publish.sh から: python tools/remote.py refetch-get / refetch-done
    import sys
    rm = Remote(os.environ.get("WORKER_URL", ""), os.environ.get("WORKER_ADMIN_TOKEN", ""))
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "refetch-get":
        print(";".join(x.get("pat", "") for x in (rm.get_cfg_json("refetch", []) or []) if x.get("pat")))
    elif cmd == "refetch-done":
        rm.put_cfg_json("refetch", [])
