"""サイトから追加されたデータ（「データを追加」で送られた xlsx / pdf）を取ってきて、問題にする。

- 1回の追加 = 1つの「データ群」（batch）。取り除く・別分野へ移動 はサイトの設定画面の奥から（本人かノートの持ち主だけ）。
- ファイルは contrib/<id>/ に保存し、次回からは取り直さない（git には入れない）。
- 取り込んだ結果（問題数・統合数）は Worker に書き戻し、サイトの一覧に表示される。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from notebook import load_notebook
from pdfq import parse_pdf_set


@dataclass
class Batch:
    id: str
    user: str
    subject: str
    status: str
    at: int
    files: list
    paths: list = field(default_factory=list)
    paths_all: list = field(default_factory=list)   # 取得した全ファイル（index はサイトのファイル番号と同じ。取れなかった所は None）
    purge: list = field(default_factory=list)
    report: list = field(default_factory=list)
    n_q: int = 0
    n_new: int = 0
    n_merged: int = 0
    ok: bool = True


def safe_name(n: str) -> str:
    return re.sub(r"[^\w.\-（）()一-龥ぁ-んァ-ヶー]", "_", n)[:100] or "file"


def fetch(remote, root: Path) -> list[Batch]:
    """取り込み対象（pending / active / failed）のデータ群。removed は返すが中身は読まない。"""
    if not remote.enabled:
        return []
    try:
        items = remote.contrib_list()
    except Exception as e:  # noqa: BLE001
        print(f"※ サイトから追加されたデータの一覧を取得できませんでした: {e}")
        return []
    out = []
    for it in items:
        b = Batch(it["id"], it["user"], it["subject"], it["status"], int(it.get("at") or 0), it.get("files") or [])
        out.append(b)
        if b.status == "removed":
            continue
        d = root / b.id
        d.mkdir(parents=True, exist_ok=True)
        (d / "info.json").write_text(json.dumps(it, ensure_ascii=False, indent=1), "utf-8")
        for n, f in enumerate(b.files):
            p = d / f"{n}_{safe_name(f.get('name', 'file'))}"
            if not p.exists() or p.stat().st_size != f.get("size", -1):
                if f.get("purged"):
                    b.report.append(f"{f.get('name')}: サイト側の元ファイルは取り込み後に削除済みで、このPCにもありません（以前 publish したPCの contrib/ を使ってください）")
                    b.ok = False
                    continue
                try:
                    p.write_bytes(remote.contrib_file(b.id, n, int(f.get("parts") or 1)))
                    print(f"  追加データを取得: {b.user}「{f.get('name')}」→ {b.subject}")
                except Exception as e:  # noqa: BLE001
                    b.report.append(f"{f.get('name')}: 取得できませんでした（{e}）")
                    b.ok = False
                    continue
            b.paths.append(p)
        b.paths_all = [d / f"{n}_{safe_name(f.get('name', 'file'))}" for n, f in enumerate(b.files)]
    return out


SLIDE_EXT = {".pptx", ".ppt", ".odp", ".key"}


def looks_like_slides(p: Path) -> bool:
    """追加されたファイルが、問題ではなく講義スライドらしいか。
    pptx 等は無条件でスライド。PDF は「横長のページが大半・3ページ以上・問題/別冊/正答表の形ではない・1ページの文字が少なめ」のとき。"""
    ext = p.suffix.lower()
    if ext in SLIDE_EXT:
        return True
    if ext != ".pdf":
        return False
    try:
        from pdfq import _fitz, classify
        doc = _fitz().open(p)
    except Exception:  # noqa: BLE001
        return False
    n = len(doc)
    if n < 3:
        return False
    land = sum(1 for pg in doc if pg.rect.width > pg.rect.height * 1.15)
    if land < 0.7 * n:
        return False
    if classify(doc) in ("questions", "figures", "answers"):
        return False
    chars = sum(len(pg.get_text()) for pg in doc) / n
    return chars < 1500


def route_slides(batches: list, slides_root: Path, find_folder) -> int:
    """データ群の中のスライドらしいファイルを slides/〔分野〕/ にコピーし、問題の取り込み対象から外す。"""
    import shutil
    moved = 0
    for b in batches:
        if getattr(b, "qs", None) is not None or b.status == "removed":
            continue
        keep = []
        for pth in b.paths:
            try:
                is_sl = looks_like_slides(pth)
            except Exception:  # noqa: BLE001
                is_sl = False
            if not is_sl:
                keep.append(pth)
                continue
            folder = find_folder(slides_root, b.subject) or (slides_root / b.subject)
            folder.mkdir(parents=True, exist_ok=True)
            dst = folder / re.sub(r"^\d+_", "", pth.name)
            if not dst.exists():
                shutil.copy2(pth, dst)
            b.report.append(f"{pth.name}: 講義スライドとして slides/{folder.name}/ に登録しました")
            moved += 1
            b.slides_n = getattr(b, "slides_n", 0) + 1
        b.paths = keep
    return moved


REF_EXT = {".pdf", ".docx", ".xlsx", ".xlsm", ".csv", ".pptx"}


def _is_question_book(p: Path) -> bool:
    try:
        import openpyxl
        from notebook import SHEETS
        names = [n for k in ("past", "original") for n in SHEETS[k][0]]
        return any(any(n in ws for n in names) for ws in openpyxl.load_workbook(p, read_only=True).sheetnames)
    except Exception:  # noqa: BLE001
        return False


def reference_paths(batches: list) -> list[tuple[str, Path]]:
    """サイトから追加されたファイルのうち、参考資料として表示するもの（問題として読むPDFは除く）。"""
    out = []
    for b in batches:
        if getattr(b, "qs", None) is not None:
            continue
        for pth in b.paths:
            if pth.suffix.lower() not in REF_EXT:
                continue
            if pth.suffix.lower() in (".xlsx", ".xlsm") and _is_question_book(pth):
                continue      # 問題の入った学習ノートは問題として取り込むので、参考資料にはしない（答えがそのまま見えてしまう）
            if pth.suffix.lower() == ".pdf":
                try:
                    import ocr
                    from pdfq import _fitz, classify
                    doc = _fitz().open(ocr.ensure_text(pth))   # スキャンの問題PDFも OCR 後の文字で判定
                    doc._scanned = True
                    if classify(doc) in ("questions", "figures", "answers"):
                        continue
                except Exception:  # noqa: BLE001
                    continue
            name = re.sub(r"^\d+_", "", pth.name)
            out.append((f"追加データ（{b.user}）/{name}", pth))
    return out


def _parse_cached(pdfs: list, subject: str, cache_dir: Path):
    """PDF の読み取り（ページの描画・図の切り出し）は重いので、PDF と pdfq.py が前回と同じなら結果を使い回す。"""
    import hashlib
    import pickle
    src = Path(__file__).with_name("pdfq.py").read_bytes()
    h = hashlib.sha1(src + subject.encode())
    for p in pdfs:
        st = p.stat()
        h.update(f"{p.name}|{st.st_size}|{st.st_mtime_ns}".encode())
    d = cache_dir / "pdfparse"
    f = d / (h.hexdigest()[:20] + ".pkl")
    if f.exists():
        try:
            res, used = pickle.loads(f.read_bytes())
            res.used = [pdfs[i] for i in used]
            return res
        except Exception:  # noqa: BLE001
            pass
    res = parse_pdf_set(pdfs, subject)
    try:
        d.mkdir(parents=True, exist_ok=True)
        used = [i for i, p in enumerate(pdfs) if p in set(res.used)]
        keep = res.used
        res.used = []
        f.write_bytes(pickle.dumps((res, used)))
        res.used = keep
    except Exception:  # noqa: BLE001
        pass
    return res


def load_batch(b: Batch, cache_dir: Path):
    """→ (notebooks, pdf_questions)。xlsx はノートとして、pdf はまとめて1セットとして読む。"""
    if getattr(b, "qs", None) is not None:      # スプレッドシート監視から来た問題（すでに問題の形）
        return [], b.qs
    nbs, pdf_qs = [], []
    xl = [p for p in b.paths if p.suffix.lower() in (".xlsx", ".xlsm")]
    pdfs = [p for p in b.paths if p.suffix.lower() == ".pdf"]
    for p in xl:
        try:
            nbs.append(load_notebook(p, subject=b.subject))
        except Exception as e:  # noqa: BLE001
            b.report.append(f"{p.name}: 読めませんでした（{e}）")
    if pdfs:
        try:
            res = _parse_cached(pdfs, b.subject, cache_dir)
            pdf_qs = res.questions
            if pdf_qs:   # 問題として読めたPDF（問題冊子・別冊・正答表）は、文字にしたのでサイト側の元ファイルは不要
                b.purge = [i for i, pp in enumerate(b.paths_all or b.paths) if pp in set(res.used)]
            b.report += res.report
        except ImportError:
            b.report.append("PDF を読むには PyMuPDF が必要です（.venv/bin/pip install pymupdf）")
        except Exception as e:  # noqa: BLE001
            b.report.append(f"PDF を読めませんでした（{e}）")
    others = [p for p in b.paths if p not in xl and p not in pdfs]
    imgs = [p for p in others if p.suffix.lower() in (".png", ".jpg", ".jpeg")]
    docs = [p for p in others if p not in imgs]
    if imgs:
        b.report.append(f"画像だけのファイル {len(imgs)} 件は、今は問題に結び付けられません（xlsx に貼るか PDF にしてください）")
    if docs:
        b.report.append(f"{len(docs)} 件を参考資料として登録しました（スライド欄・メモの参照から開けます）")
    return nbs, pdf_qs


def local_batches(root: Path) -> list[Batch]:
    """動作確認用: root/<名前>/info.json（{"user","subject","at"}）＋ファイル群 を追加データとして読む。"""
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        info = json.loads((d / "info.json").read_text("utf-8")) if (d / "info.json").exists() else {}
        files = sorted(p for p in d.iterdir() if p.is_file() and p.name != "info.json")
        b = Batch(info.get("id") or re.sub(r"[^0-9a-f]", "", d.name.encode().hex())[:12], info.get("user", "test"),
                  info.get("subject", d.name), info.get("status", "pending"), int(info.get("at", 1)),
                  [{"name": p.name, "size": p.stat().st_size} for p in files], files)
        out.append(b)
    return out
