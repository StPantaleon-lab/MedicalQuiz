"""spec/付録_関数一覧.md を作り直す（ソースから自動生成。手で直さない）。

  .venv/bin/python tools/gen_spec.py

- docs/app.js / worker/src/index.js : 「// ---- 見出し」の区切りごとに、関数名・行番号・直前／同じ行のコメント
- worker/src/index.js               : API の入口（p === "/…" と M === "…"）
- tools/*.py                        : モジュールの説明（docstring 1行目）と、関数・クラスの説明（docstring 1行目）
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "spec" / "付録_関数一覧.md"
DESC_TSV = ROOT / "spec" / "_説明.tsv"   # コメントのない関数の説明（ファイル<TAB>名前<TAB>説明）


def _desc() -> dict:
    d = {}
    if DESC_TSV.exists():
        for l in DESC_TSV.read_text("utf-8").split("\n"):
            if l and not l.startswith("#") and l.count("\t") >= 2:
                f, n, t = l.split("\t", 2)
                d[(f.strip(), n.strip())] = t.strip()
    return d


DESC = _desc()
MISSING: list = []


def _fill(path: Path, name: str, c: str) -> str:
    if c:
        return c
    rel = str(path.relative_to(ROOT))
    t = DESC.get((rel, name), "")
    if not t:
        MISSING.append(f"{rel}\t{name}")
    return t

SEC_RE = re.compile(r"^// -{8,}\s*(.+)$|^// ={8,}\s*(.+)$|^// ----\s+(.+)$")
FN_RE = re.compile(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(|^const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")
ROUTE_RE = re.compile(r'if \(p(?: ===|\.startsWith\()\s*"(/[^"]*)"\)?(?:\s*&&\s*(?:\(?M === "(\w+)"(?:\s*\|\|\s*M === "(\w+)")?\)?))?')


def _cmt(lines: list[str], i: int) -> str:
    """i 行目の関数の説明：同じ行の末尾コメント、なければ直前の // コメント行"""
    m = re.search(r"\{\s*//\s*(.+)$", lines[i]) or re.search(r"//\s*([^\"'`]+)$", lines[i])
    if m:
        return m.group(1).strip()
    j, out = i - 1, []
    while j >= 0 and lines[j].lstrip().startswith("//") and not SEC_RE.match(lines[j]):
        out.insert(0, lines[j].strip()[2:].strip())
        j -= 1
    return " ".join(out)


def js_index(path: Path, title: str) -> list[str]:
    lines = path.read_text("utf-8").split("\n")
    out = [f"## {title}（`{path.relative_to(ROOT)}`・{len(lines)} 行）", ""]
    rows: list[str] = []

    def flush():
        if rows:
            out.extend(["| 行 | 名前 | 説明 |", "|---:|---|---|", *rows, ""])
            rows.clear()

    for i, l in enumerate(lines):
        s = SEC_RE.match(l)
        if s:
            flush()
            out.append(f"### {(s.group(1) or s.group(2) or s.group(3)).strip()}（{i + 1} 行目〜）")
            out.append("")
            continue
        f = FN_RE.match(l)
        if f:
            name = f.group(1) or f.group(2)
            c = _fill(path, name, _cmt(lines, i)).replace("|", "｜")
            rows.append(f"| {i + 1} | `{name}` | {c[:160]} |")
    flush()
    return out


def worker_routes(path: Path) -> list[str]:
    lines = path.read_text("utf-8").split("\n")
    out = ["## Worker の入口（API）", "", "`/api/…` は利用者（X-Access ＋ ユーザー名・PIN）、`/admin/…` は publish（Bearer ADMIN_TOKEN）。", "",
           "| 行 | 区分 | パス | メソッド | 説明（同じ行のコメント） |", "|---:|---|---|---|---|"]
    area = "api"
    for i, l in enumerate(lines):
        if re.match(r"^async function admin\(", l):
            area = "admin"
        if re.match(r"^async function api\(", l):
            area = "api"
        m = ROUTE_RE.search(l)
        if not m:
            continue
        ms = "/".join(x for x in (m.group(2), m.group(3)) if x) or "（全部）"
        c = re.search(r"//\s*(.+)$", l)
        star = "…" if "startsWith" in l else ""
        key = f"{area} {m.group(1)}{star} {ms}"
        d = (c.group(1).strip() if c else "") or DESC.get(("route", key), "")
        if not d:
            MISSING.append(f"route\t{key}")
        out.append(f"| {i + 1} | {area} | `{m.group(1)}{star}` | {ms} | {d.replace('|', '｜')[:140]} |")
    return out + [""]


def py_index() -> list[str]:
    out = ["## ビルド（`tools/*.py`）", ""]
    for f in sorted((ROOT / "tools").glob("*.py")):
        src = f.read_text("utf-8")
        try:
            t = ast.parse(src)
        except SyntaxError:
            continue
        doc = (ast.get_docstring(t) or "").strip().split("\n")[0]
        out += [f"### `{f.relative_to(ROOT)}`（{src.count(chr(10))} 行）", "", doc, "", "| 行 | 名前 | 説明 |", "|---:|---|---|"]
        for n in t.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                d = _fill(f, n.name, (ast.get_docstring(n) or "").strip().split("\n")[0]).replace("|", "｜")
                kind = "class " if isinstance(n, ast.ClassDef) else ""
                out.append(f"| {n.lineno} | `{kind}{n.name}` | {d[:160]} |")
                if isinstance(n, ast.ClassDef):
                    for m in n.body:
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("__"):
                            dm = _fill(f, f"{n.name}.{m.name}", (ast.get_docstring(m) or "").strip().split("\n")[0]).replace("|", "｜")
                            out.append(f"| {m.lineno} | `　.{m.name}` | {dm[:160]} |")
        out.append("")
    return out


def main() -> None:
    doc = ["# 付録：関数一覧（自動生成）", "",
           "`tools/gen_spec.py` がソースから作ります。手で直さず、ソースのコメントを直してから作り直してください。", ""]
    doc += js_index(ROOT / "docs" / "app.js", "画面（クライアント）")
    doc += worker_routes(ROOT / "worker" / "src" / "index.js")
    doc += js_index(ROOT / "worker" / "src" / "index.js", "Worker（関数）")
    doc += py_index()
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text("\n".join(doc) + "\n", "utf-8")
    print(f"{OUT.relative_to(ROOT)} を書きました（{len(doc)} 行）")
    if MISSING:
        print(f"説明のない関数 {len(MISSING)} 個（ソースにコメントを書くか、spec/_説明.tsv に足してください）:")
        for m in MISSING:
            print("  " + m)


if __name__ == "__main__":
    main()
