"""問題に付く画像の整理（縮小・形式変換・ID付け）と Worker への送信。

画像は暗号化データ（GitHub）には入れず、スライドと同じく Worker（KV）に置いて、
ログインした人だけが /api/img/<id> で見られるようにする。中身が同じ画像は1回しか送らない。
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

MAX_SIDE = 1600


def _prep(data: bytes) -> tuple[bytes, str, int, int]:
    """大きすぎる画像は縮小し、写真は JPEG・図や線画は PNG にする。"""
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return data, "image/png" if data[:4] == b"\x89PNG" else "image/jpeg", 0, 0
    im = Image.open(io.BytesIO(data))
    im.load()
    if im.mode in ("P", "LA", "RGBA") and "transparency" in im.info or im.mode in ("LA", "RGBA"):
        bg = Image.new("RGB", im.size, "white")
        im = im.convert("RGBA")
        bg.paste(im, mask=im.split()[-1])
        im = bg
    elif im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    if max(im.size) > MAX_SIDE:
        r = MAX_SIDE / max(im.size)
        im = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))), Image.LANCZOS)
    # 色数が少ない（図・心電図・表など）→ PNG、それ以外（写真）→ JPEG
    small = im.convert("RGB").resize((min(im.width, 200), min(im.height, 200)))
    colors = small.getcolors(4096)
    out = io.BytesIO()
    if colors is not None and len(colors) < 256:
        im.save(out, "PNG", optimize=True)
        return out.getvalue(), "image/png", im.width, im.height
    im.convert("RGB").save(out, "JPEG", quality=82, optimize=True)
    return out.getvalue(), "image/jpeg", im.width, im.height


class Media:
    def __init__(self, cache_dir: Path):
        self.dir = cache_dir / "img"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.items: dict[str, tuple[Path, str]] = {}   # id -> (ファイル, content-type)

    def add(self, data: bytes, cap: str = "") -> dict:
        raw_id = hashlib.sha256(data).hexdigest()[:20]
        hit = next(self.dir.glob(raw_id + ".*"), None)
        if hit:
            ctype = "image/png" if hit.suffix == ".png" else "image/jpeg"
            w, h = _size(hit)
        else:
            out, ctype, w, h = _prep(data)
            hit = self.dir / (raw_id + (".png" if ctype == "image/png" else ".jpg"))
            hit.write_bytes(out)
        self.items[raw_id] = (hit, ctype)
        return {"id": raw_id, "w": w, "h": h, "cap": cap}

    def upload(self, remote) -> tuple[int, int]:
        """まだ Worker にない画像だけ送る。戻り値: (送った数, 全体)"""
        if not remote.enabled or not self.items:
            return 0, len(self.items)
        have = remote.list_imgs()
        sent = []
        for iid, (p, ctype) in self.items.items():
            if iid not in have:
                remote.put_img(iid, p.read_bytes(), ctype)
                sent.append(iid)
        remote.add_imgs(sent)
        return len(sent), len(self.items)


def _size(p: Path) -> tuple[int, int]:
    try:
        from PIL import Image  # type: ignore
        with Image.open(p) as im:
            return im.width, im.height
    except Exception:  # noqa: BLE001
        return 0, 0
