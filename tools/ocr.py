"""文字のないPDF（スキャン・画像だけ）に OCR で文字の層を付ける。

- tesseract（日本語データ jpn つき）が要る: sudo apt install tesseract-ocr tesseract-ocr-jpn
- 結果は .cache/ocr/ に中身のハッシュで保存し、同じファイルは二度と読み直さない。
- 文字の層つき PDF を作るので、問題の読み取り・スライドの検索・画面での文字選択にそのまま使える。
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
import os
from pathlib import Path

CACHE = Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent) / ".cache" / "ocr"
_warned = False


def _fitz():
    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore
    return fitz


def available() -> bool:
    if not shutil.which("tesseract"):
        return False
    r = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True)
    return "jpn" in (r.stdout + r.stderr)


def has_text(pdf: Path, probe: int = 6) -> bool:
    """最初の数ページに、ふつうに読める文字があるか。"""
    try:
        doc = _fitz().open(pdf)
    except Exception:  # noqa: BLE001
        return True
    n = min(len(doc), probe)
    return n == 0 or sum(len(doc[i].get_text().strip()) for i in range(n)) >= 20 * n


def ocr_pdf(src: Path, dpi: int = 300, langs: str = "jpn") -> Path | None:
    global _warned
    if not available():
        if not _warned:
            print("  ※ 文字のないPDFがありますが OCR（tesseract）が使えません。"
                  "sudo apt install tesseract-ocr tesseract-ocr-jpn のあと、もう一度 publish してください")
            _warned = True
        return None
    h = hashlib.sha1(src.read_bytes()).hexdigest()[:20]
    out = CACHE / f"ocr2_{h}.pdf"
    if out.exists():
        return out
    fitz = _fitz()
    CACHE.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(src)
    res = fitz.open()
    print(f"  OCR: {src.name}（{len(doc)} ページ。初回だけ時間がかかります）")
    with tempfile.TemporaryDirectory() as td:
        for i, pg in enumerate(doc):
            png = Path(td) / f"p{i}.png"
            pg.get_pixmap(dpi=dpi).save(png)
            base = Path(td) / f"p{i}"
            r = subprocess.run(["tesseract", str(png), str(base), "-l", langs, "--psm", "4", "-c", "preserve_interword_spaces=1", "pdf"], capture_output=True, text=True)
            one = base.with_suffix(".pdf")
            if r.returncode == 0 and one.exists():
                res.insert_pdf(fitz.open(one))
            else:  # このページだけ失敗したら、画像のまま入れる（ページ数を合わせる）
                res.insert_pdf(doc, from_page=i, to_page=i)
    res.save(out)
    return out


def ensure_text(pdf: Path) -> Path:
    """文字があればそのまま、なければ OCR した PDF を返す（OCR できなければ元のまま）。"""
    if has_text(pdf):
        return pdf
    return ocr_pdf(pdf) or pdf
