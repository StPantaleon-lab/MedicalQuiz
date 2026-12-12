"""講義スライド（slides/〔科目〕/）の読み取りと、問題・講義との対応付け。

- PDF はページごとに文字を取り出す。pptx は LibreOffice があれば PDF に変換してから同じ扱い
  （ない場合は文字だけ AI 質問に使い、ビューアには出さない）。
- 講義（L1, L2 …）とファイルの対応:
    1) slides/〔科目〕/対応.txt に「L1 = ファイル名の一部」と書いてあればそれを優先
    2) ファイル名に講義タイトルや「L1」「講義1」「第1回」が含まれていればそれ
    3) なければ本文と講義スライドまとめ（タイトル・主な内容）の類似度で推定
- 問題ごとの関連ページ: 問題文＋正解＋解説と各ページの文字の類似度（文字2-gram の TF-IDF）。
  その問題の講義に対応するファイルを優先し、上位3ページを候補として持たせる。
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import subprocess
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

VIEWABLE = {".pdf", ".pptx", ".ppt", ".odp"}
DOCS = {".docx", ".doc", ".odt", ".rtf", ".xlsx", ".xlsm", ".xls", ".ods", ".csv"}   # 参考資料（PDFにして表示）
PROBLEMS: list[tuple[str, str]] = []
PROBLEMS_BY: dict = {}   # フォルダ → [(ファイル, 理由)]


def _prob(folder, rel, why):
    PROBLEMS.append((rel, why))
    PROBLEMS_BY.setdefault(str(folder), []).append((rel, why))   # (ファイル, 理由) 読めなかった資料。サイトの設定画面に出して「取り直す」を押せるようにする
TEXT_ONLY = {".txt", ".md"}
KV_MAX = int(float(os.environ.get("SLIDE_MAX_MB", "300") or 300) * 1024 * 1024)  # 表示用に Worker に置く PDF の上限（24MB 超は 20MB ずつに分けて置く）


@dataclass
class SlideFile:
    rel: str                       # slides/〔科目〕/ からの相対パス
    path: Path                     # 元ファイル
    pages: list[str]               # ページごとの文字
    pdf: Path | None = None        # 表示用 PDF（pptx は変換後）
    id: str = ""                   # PDF の内容ハッシュ（Worker 上のキー）
    lec: str = ""                  # 対応する講義（L1 など）
    how: str = ""                  # 対応の根拠
    size: int = 0
    vecs: list = field(default_factory=list, repr=False)


# ------------------------------------------------------------------ 文字の取り出し
def _pdf_pages(p: Path) -> list[str]:
    if shutil.which("pdftotext"):
        r = subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True, timeout=300)
        pages = r.stdout.split("\f")
        if pages and not pages[-1].strip():
            pages = pages[:-1]
        if any(x.strip() for x in pages):
            return pages
        # pdftotext で文字が取れない PDF（一部の日本語フォント）は PyMuPDF で読む
    try:
        import fitz  # type: ignore
        return [pg.get_text() for pg in fitz.open(p)]
    except ImportError:
        print(f"  ※ {p.name}: pdftotext も PyMuPDF もないため読めません（sudo apt install poppler-utils）")
        return []


def _pptx_pages(p: Path) -> list[str]:
    try:
        from pptx import Presentation  # type: ignore
    except ImportError:
        return []
    out = []
    for sl in Presentation(p).slides:
        out.append("\n".join(sh.text_frame.text for sl_sh in [sl] for sh in sl_sh.shapes if sh.has_text_frame))
    return out


def _to_pdf(p: Path, cache: Path) -> Path | None:
    """pptx などを LibreOffice で PDF に変換（内容ハッシュでキャッシュ）。"""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return None
    h = hashlib.sha1(p.read_bytes()).hexdigest()[:16]
    out = cache / f"{h}.pdf"
    if out.exists():
        return out
    cache.mkdir(parents=True, exist_ok=True)
    tmp = cache / f"tmp_{h}"
    tmp.mkdir(exist_ok=True)
    try:
        subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", str(tmp), str(p)],
                       capture_output=True, timeout=600)
        got = next(tmp.glob("*.pdf"), None)
        if got:
            got.replace(out)
            return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return None


def _doc_text_pages(p: Path) -> list[str]:
    """LibreOffice がないときの文字の取り出し（docx: 約1500字ごと、xlsx/csv: シートごと）。"""
    ext = p.suffix.lower()
    try:
        if ext == ".docx":
            import docx  # type: ignore
            text = "\n".join(x.text for x in docx.Document(p).paragraphs)
            return [text[i:i + 1500] for i in range(0, max(len(text), 1), 1500)]
        if ext in (".xlsx", ".xlsm"):
            import openpyxl
            wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
            out = []
            for ws in wb.worksheets:
                rows = ["\t".join("" if v is None else str(v) for v in r) for r in ws.iter_rows(values_only=True)]
                out.append(f"［{ws.title}］\n" + "\n".join(r for r in rows if r.strip()))
            return out
        if ext == ".csv":
            return [p.read_text("utf-8", errors="ignore")]
    except Exception:  # noqa: BLE001
        pass
    return []


def _text_pdf(pages: list[str], cache: Path, h: str) -> Path | None:
    """文字だけの PDF を作る（表示・検索・文字選択用）。"""
    try:
        try:
            import pymupdf as fitz  # type: ignore
        except ImportError:
            import fitz  # type: ignore
    except ImportError:
        return None
    out = cache / f"txt_{h}.pdf"
    if out.exists():
        return out
    cache.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    for text in pages or [""]:
        lines, chunk = text.splitlines() or [""], []
        for ln in lines + [None]:
            if ln is not None and sum(len(x) // 56 + 1 for x in chunk) + len(ln) // 56 + 1 <= 66:
                chunk.append(ln)
                continue
            pg = doc.new_page(width=595, height=842)
            pg.insert_textbox(fitz.Rect(30, 30, 565, 812), "\n".join(chunk), fontname="japan", fontsize=8.5)
            chunk = [] if ln is None else [ln]
    doc.save(out)
    return out


def load_folder(folder: Path, cache: Path, extra=()) -> list[SlideFile]:
    """extra: [(表示名, パス)] フォルダの外の資料（サイトから追加されたデータなど）も一緒に読む。"""
    files = []
    if not folder.is_dir() and not extra:
        return files
    warned_soffice = False
    # リンク（ショートカット）は辿らない・深さ8まで・同じ中身のファイルは1回だけ
    import os
    paths = []
    for dp, dns, fns in (os.walk(folder, followlinks=False) if folder.is_dir() else ()):
        if len(Path(dp).relative_to(folder).parts) >= 8:
            dns[:] = []
        dns[:] = sorted(d for d in dns if not d.startswith("."))
        paths += [Path(dp) / f for f in fns]
    try:   # Drive から取れなかったファイル（gdrive_fetch.py の記録）
        import json as _j0
        for k, v in (_j0.loads((folder / ".drive_status.json").read_text("utf-8")).get("failed") or {}).items():
            _prob(folder, k, "Drive から取得できませんでした: " + str(v.get("err", ""))[:150])
    except (OSError, ValueError):
        pass
    seen_hash = set()
    # 大きなファイルを毎回全部読まない: 「パス・サイズ・更新日時」が前回と同じなら前回の SHA1 を使う
    import json as _js
    sidx_path = cache / "stat_index.json"
    try:
        sidx = _js.loads(sidx_path.read_text("utf-8"))
    except (OSError, ValueError):
        sidx = {}
    sidx_new, n_read = {}, 0

    def _sha(pth: Path) -> str:
        nonlocal n_read
        st = pth.stat()
        key = str(pth)
        ent = sidx.get(key)
        if ent and ent[0] == st.st_size and ent[1] == st.st_mtime_ns:
            sidx_new[key] = ent
            return ent[2]
        n_read += 1
        h_ = hashlib.sha1(pth.read_bytes()).hexdigest()
        sidx_new[key] = [st.st_size, st.st_mtime_ns, h_]
        return h_

    rels = {p: str(p.relative_to(folder)) for p in paths}
    for label, ep in extra:
        rels[Path(ep)] = label
    for p in sorted(paths) + [Path(ep) for _, ep in extra]:
        if p.is_symlink() or not p.is_file() or p.name.startswith((".", "~$")) or p.name == "対応.txt":
            continue
        try:
            h = _sha(p)
        except OSError:
            continue
        if h in seen_hash:
            continue
        seen_hash.add(h)
        ext = p.suffix.lower()
        rel = rels[p]
        # 前に読めなかった中身（パスワード付き・壊れている）は、中身が変わるまで読まない
        bad = cache / f"bad_{h[:20]}.txt"
        if bad.exists() and any(x.strip() and x.strip() in rel for x in os.environ.get("REFETCH_PATS", "").split(";")):
            bad.unlink()
        if bad.exists():
            _prob(folder, rel, bad.read_text("utf-8")[:200])
            continue
        # 同じ中身なら前回抜き出した文字を使う（pdftotext・変換を省く）
        tc = cache / f"text_{h[:20]}.json"
        if tc.exists():
            try:
                import json as _j
                d = _j.loads(tc.read_text("utf-8"))
                pdf = Path(d["pdf"]) if d.get("pdf") else None
                if pdf is None or pdf.exists():
                    f = SlideFile(rel, p, d["pages"], pdf=pdf, id=d.get("id", ""), size=d.get("size", 0))
                    files.append(f)
                    continue
            except Exception:  # noqa: BLE001
                pass
        try:
            if ext == ".pdf":
                import ocr as _ocr
                src = _ocr.ensure_text(p)   # スキャンPDFは OCR して文字の層をつける（検索・AI質問・文字選択に使える）
                f = SlideFile(rel, p, _pdf_pages(src), pdf=src)
            elif ext in VIEWABLE:
                pdf = _to_pdf(p, cache)
                if pdf:
                    f = SlideFile(rel, p, _pdf_pages(pdf), pdf=pdf)
                else:
                    if not warned_soffice:
                        print("  ※ pptx を画面に表示するには LibreOffice が必要です（sudo apt install libreoffice-impress）。"
                              "今回は文字だけ AI 質問に使います")
                        warned_soffice = True
                    f = SlideFile(rel, p, _pptx_pages(p) if ext == ".pptx" else [])
            elif ext in DOCS:   # Word・Excel などの参考資料
                pdf = _to_pdf(p, cache)
                if not pdf:
                    pdf = _text_pdf(_doc_text_pages(p), cache, h[:16])
                if not pdf:
                    _prob(folder, rel, "PDF にできませんでした（LibreOffice がない／ファイルが壊れている）")
                    continue
                f = SlideFile(rel, p, _pdf_pages(pdf), pdf=pdf)
            elif ext in TEXT_ONLY:
                f = SlideFile(rel, p, [p.read_text("utf-8", errors="ignore")])
            else:
                continue
        except Exception as e:  # noqa: BLE001
            print(f"  ※ {rel}: 読み取り失敗 {e}（中身が変わるか「取り直す」まで、次からは読みません）")
            _prob(folder, rel, f"読み取り失敗: {str(e)[:150]}")
            try:
                bad.write_text(f"読み取り失敗: {str(e)[:150]}", "utf-8")
            except OSError:
                pass
            continue
        if f.pdf and not any(x.strip() for x in f.pages) and ext in VIEWABLE | DOCS:
            _prob(folder, rel, "文字が読み取れません（画像だけ。OCR できない環境の可能性）")
        f.pages = [re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", t)).strip() for t in f.pages]
        if f.pdf:
            b = f.pdf.read_bytes()
            f.id = hashlib.sha1(b).hexdigest()[:20]
            f.size = len(b)
        files.append(f)
        try:
            import json as _j
            cache.mkdir(parents=True, exist_ok=True)
            tc.write_text(_j.dumps({"pages": f.pages, "pdf": str(f.pdf) if f.pdf else None, "id": f.id, "size": f.size},
                                   ensure_ascii=False), "utf-8")
        except OSError:
            pass
    try:
        cache.mkdir(parents=True, exist_ok=True)
        sidx_path.write_text(_js.dumps({**sidx, **sidx_new}, ensure_ascii=False), "utf-8")
    except OSError:
        pass
    if n_read:
        print(f"  講義資料 {folder.name}: 新しい・変わったファイル {n_read} 個を読み込みました（ほか {len(sidx_new) - n_read} 個は前回と同じなので読み飛ばし）")
    return files


def context_text(files: list[SlideFile]) -> str:
    parts = []
    for f in files:
        body = "\n".join(f"[p.{i + 1}] {t}" if f.pdf else t for i, t in enumerate(f.pages) if t)
        if body.strip():
            parts.append(f"\n## 講義資料「{f.rel}」{'（' + f.lec + '）' if f.lec else ''}\n{body}")
    return "\n".join(parts)


# ------------------------------------------------------------------ 類似度
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"[\s\W_]+", "", s)


def _grams(s: str) -> Counter:
    s = _norm(s)
    return Counter(s[i:i + 2] for i in range(len(s) - 1))


class Tfidf:
    def __init__(self, docs: list[Counter]):
        n = max(1, len(docs))
        df = Counter()
        for d in docs:
            df.update(d.keys())
        self.idf = {g: math.log((n + 1) / (c + 0.5)) for g, c in df.items()}
        self.default = math.log(n + 1) + 1

    def vec(self, c: Counter) -> dict:
        v = {g: (1 + math.log(k)) * self.idf.get(g, self.default) for g, k in c.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {g: x / norm for g, x in v.items()}


def _cos(a: dict, b: dict) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(g, 0.0) for g, x in a.items())


# ------------------------------------------------------------------ 対応付け
_UNIT_PAT = re.compile(r"(?:^|[^a-z0-9])(?:l|講義|第)\s*0*(\d{1,2})(?:回|講)?(?![0-9])", re.I)


def _manual_map(folder: Path) -> list[tuple[str, str]]:
    p = folder / "対応.txt"
    if not p.exists():
        return []
    out = []
    for line in p.read_text("utf-8", errors="ignore").splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r"^(\S+?)\s*[=＝:：]\s*(.+)$", line)
        if m:
            out.append((m.group(1).upper(), m.group(2).strip()))
    return out


def assign_lectures(folder: Path, files: list[SlideFile], lectures: list[dict], units: dict) -> None:
    """各ファイルがどの講義（L1 など）のものかを決める。"""
    if not files:
        return
    manual = _manual_map(folder)
    titles = {u: (t or "") for u, t in units.items()}
    lec_text = {}
    for lc in lectures:
        u = lc.get("unit")
        if u:
            lec_text[u] = " ".join(str(lc.get(k, "") or "") for k in ("title", "content", "terms"))
    for u, t in titles.items():
        lec_text.setdefault(u, t)
    # 本文の類似度用
    docs = [_grams(" ".join(f.pages)) for f in files] + [_grams(t) for t in lec_text.values()]
    tf = Tfidf(docs)
    lvec = {u: tf.vec(_grams(t)) for u, t in lec_text.items() if t}
    for f in files:
        name = _norm(Path(f.rel).stem)
        # 1) 手動
        hit = next((u for u, pat in manual if _norm(pat) and _norm(pat) in _norm(f.rel)), None)
        if hit:
            f.lec, f.how = hit, "対応.txt"
            continue
        # 2) ファイル名にタイトル
        cands = [u for u, t in titles.items() if len(_norm(t)) >= 2 and _norm(t) in name]
        if cands:
            f.lec, f.how = max(cands, key=lambda u: len(_norm(titles[u]))), "ファイル名（タイトル）"
            continue
        m = _UNIT_PAT.search(unicodedata.normalize("NFKC", Path(f.rel).stem))
        if m and f"L{int(m.group(1))}" in titles:
            f.lec, f.how = f"L{int(m.group(1))}", "ファイル名（番号）"
            continue
        # 3) 本文
        fv = tf.vec(_grams(" ".join(f.pages)))
        best = max(((_cos(fv, v), u) for u, v in lvec.items()), default=(0, ""))
        if best[0] >= 0.12:
            f.lec, f.how = best[1], f"本文の類似度 {best[0]:.2f}"


def index_pages(files: list[SlideFile]) -> Tfidf:
    tf = Tfidf([_grams(t) for f in files for t in f.pages])
    for f in files:
        f.vecs = [tf.vec(_grams(t)) for t in f.pages]
    return tf


def _postings(files: list) -> dict:
    """{文字の並び: [(ファイル番号, ページ番号(0始まり), 重み)]} — 全ページと総当たりで比べずに済ませる"""
    key = tuple(id(f) for f in files)
    if _POST.get("key") == key:
        return _POST["post"]
    post: dict = {}
    for fi, f in enumerate(files):
        if not f.pdf:
            continue
        for pi, pv in enumerate(f.vecs):
            for g, w in pv.items():
                post.setdefault(g, []).append((fi, pi, w))
    _POST.clear()
    _POST.update(key=key, post=post)
    return post


_POST: dict = {}


def question_text(q: dict) -> str:
    ans = [o.get("text", "") for o in q.get("options", []) if o.get("id") in q.get("answer", [])]
    return " ".join([q.get("stem", ""), " ".join(ans), (q.get("explanation") or "")[:600], q.get("topic", "") or ""])


def match_question(q: dict, files: list[SlideFile], tf: Tfidf, k: int = 3) -> list[list]:
    """[[ファイル番号, ページ(1始まり), スコア], …] を返す（表示できるファイルだけ）。"""
    qv = tf.vec(_grams(question_text(q)))
    if not qv:
        return []
    unit = q.get("unit") or ""
    known = unit and unit != "未分類"
    post = _postings(files)
    acc: dict = {}
    for g, x in qv.items():
        for fi, pi, w in post.get(g, ()):
            acc[(fi, pi)] = acc.get((fi, pi), 0.0) + x * w
    scored = []
    for (fi, pi), sc in acc.items():
        f = files[fi]
        same = known and f.lec == unit
        # 同じ講義のファイルは弱い一致でも採用。別の講義のファイルは強く一致したときだけ
        need = 0.04 if same else (0.15 if known and f.lec else 0.11)
        scored.append((sc * (1.35 if same else 1.0), sc >= need, fi, pi + 1))
    scored.sort(reverse=True)
    out = [[fi, p, round(s, 3)] for s, ok, fi, p in scored if ok][:k]
    # その講義のファイルがあるのに候補に入らなかったら、そのファイルを開く（一致が弱ければ1ページ目）
    if known and not any(files[fi].lec == unit for fi, _, _ in out):
        best = next(((s, fi, p) for s, _, fi, p in scored if files[fi].lec == unit), None)
        if best is None:     # 一致する文字が1つも無い → 総当たりのときと同じく、その講義の最後のファイルの1ページ目
            fis = [fi for fi, f in enumerate(files) if f.pdf and f.lec == unit and any(f.vecs)]
            best = (0.0, fis[-1], 1) if fis else None
        if best:
            out.append([best[1], best[2] if best[0] >= 0.03 else 1, round(best[0], 3)])
    return out


# ------------------------------------------------------------------ 科目をまたいだ検索（選択肢ごとの参考スライド）
class GlobalIndex:
    """全科目の表示できるページを1つにまとめた索引（転置索引で速く引く）。"""

    def __init__(self, by_subject: dict):
        self.docs = []          # (subject, file_id, page, text)
        for subj, files in by_subject.items():
            for f in files:
                if f.pdf and f.id:
                    for i, txt in enumerate(f.pages):
                        if txt.strip():
                            self.docs.append((subj, f.id, i + 1, txt))
        import hashlib
        self.docs.sort(key=lambda d: (d[0], d[1], d[2]))
        self.tf = Tfidf([_grams(d[3]) for d in self.docs])
        # 並び順に左右されない署名（Python の set の順番は実行ごとに変わるため、順番で署名すると毎回作り直しになる）
        self.docs.sort(key=lambda d: (d[0], d[1], d[2]))
        self.sig = hashlib.sha1("|".join(f"{d[0]}:{d[1]}:{d[2]}:{hashlib.md5(d[3].encode()).hexdigest()[:6]}"
                                         for d in self.docs).encode()).hexdigest()[:16]
        self.post: dict = {}
        for di, d in enumerate(self.docs):
            for g, w in self.tf.vec(_grams(d[3])).items():
                self.post.setdefault(g, []).append((di, w))

    def doc_keys(self) -> list:
        """各ページの識別（科目:ファイル:ページ:本文のハッシュ）。前回からの増減を調べる用"""
        import hashlib
        return [f"{d[0]}:{d[1]}:{d[2]}:{hashlib.md5(d[3].encode()).hexdigest()[:6]}" for d in self.docs]

    def sub_post(self, dis) -> dict:
        """一部のページだけの転置索引（増えたページだけを調べる用）"""
        dis = set(dis)
        return {g: [x for x in lst if x[0] in dis] for g, lst in self.post.items() if any(x[0] in dis for x in lst)}

    def search(self, text: str, subject: str = "", k: int = 1, need: float = 0.12, post: dict = None):
        qv = self.tf.vec(_grams(text))
        if not qv:
            return []
        acc: dict = {}
        post = self.post if post is None else post
        for g, w in qv.items():
            for di, dw in post.get(g, ()):
                acc[di] = acc.get(di, 0.0) + w * dw
        out = []
        for di, sc in sorted(acc.items(), key=lambda x: -x[1] * (1.2 if self.docs[x[0]][0] == subject else 1)):
            if sc < need:
                break
            out.append([self.docs[di][1], self.docs[di][2], round(sc, 3)])
            if len(out) >= k:
                break
        return out

    def texts_by_subject(self) -> dict:
        out: dict = {}
        for subj, fid, page, txt in self.docs:
            out.setdefault(subj, []).append({"f": fid, "p": page, "t": re.sub(r"\s+", " ", txt)[:4000]})
        return out


def option_texts(q: dict) -> dict:
    """選択肢ごとの検索文（選択肢の文＋その選択肢の解説）。"""
    out = {}
    for o in q.get("options", []):
        t = " ".join([o.get("text", ""), o.get("expl", "") or ""]).strip()
        if q.get("flags") and "○×" in q["flags"]:
            t = q.get("stem", "")[:300] + " " + (o.get("expl") or "")
        if len(t) >= 4:
            out[o.get("id")] = t
    return out
