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
                try:
                    p.write_bytes(remote.contrib_file(b.id, n))
                    print(f"  追加データを取得: {b.user}「{f.get('name')}」→ {b.subject}")
                except Exception as e:  # noqa: BLE001
                    b.report.append(f"{f.get('name')}: 取得できませんでした（{e}）")
                    b.ok = False
                    continue
            b.paths.append(p)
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
            dst = folder / pth.name
            if not dst.exists():
                shutil.copy2(pth, dst)
            b.report.append(f"{pth.name}: 講義スライドとして slides/{folder.name}/ に登録しました")
            moved += 1
            b.slides_n = getattr(b, "slides_n", 0) + 1
        b.paths = keep
    return moved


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
            res = parse_pdf_set(pdfs, b.subject)
            pdf_qs = res.questions
            b.report += res.report
        except ImportError:
            b.report.append("PDF を読むには PyMuPDF が必要です（.venv/bin/pip install pymupdf）")
        except Exception as e:  # noqa: BLE001
            b.report.append(f"PDF を読めませんでした（{e}）")
    others = [p for p in b.paths if p not in xl and p not in pdfs]
    if others:
        b.report.append(f"画像だけのファイル {len(others)} 件は、今は問題に結び付けられません（xlsx に貼るか PDF にしてください）")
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
