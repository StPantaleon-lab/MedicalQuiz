"""資格試験の学習まとめ（「過去問ログ」シートのある xlsx）を、試験ごとの学習ノートに分ける。

「複数分野の資格試験勉強」スレッドで作っている `法律系資格_学習まとめ.xlsx`（宅建・行政書士・司法書士…）や
`応用情報_学習まとめ.xlsx` は、1つのファイルに複数の試験が入り、形も医学の学習ノートと違う。
publish では notes/ のファイルのうち「過去問ログ」シートがあるものを、ここで試験ごとの
〔試験〕_学習ノート.xlsx（問題解説＋講義スライドまとめの形）に作り直してから、いつもの読み取りに渡す。

過去問ログの列（見出しの一部で探す）:
  試験・年度（ブロックの先頭行だけに書かれる → 下の行に引き継ぐ） / 問 / 問題文＋選択肢 / 正解・解説 / 分野・テーマ / 参照シート
- 単元：参照シート（例「権利関係_民法等【共通】」→「権利関係_民法等」）。なければ分野・テーマのかっこの前。
- 単元の中身（AI 質問の文脈）：参照シートの文字。
- 問題文が要約だけの行（「原本PDF参照」・選択肢がない）は出題できないので、問題にせず数だけ報告する。
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path

import openpyxl

LOG_SHEET = "過去問ログ"
COLS = {
    "exam": ["試験", "年度"], "no": ["問"], "stem": ["問題文", "選択肢"], "ans": ["正解", "解説"],
    "theme": ["分野", "テーマ"], "ref": ["参照"],
}
ERA = {"R": 2018, "令和": 2018, "H": 1988, "平成": 1988}
SUMMARY_ONLY = re.compile(r"原本\s*PDF\s*参照|詳細な問題文")
OPT_MARK = re.compile(r"(?m)^\s*(?:[1-5１-５]|[ア-オ]|[（(]?[1-5１-５ア-オ][)）])[\s　.．、:：]")


def _s(v) -> str:
    if v is None:
        return ""
    return str(v).replace("_x000D_", "").strip()


def _n(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


def has_log(path: Path) -> bool:
    try:
        wb = openpyxl.load_workbook(path, read_only=True)
        ok = LOG_SHEET in wb.sheetnames
        wb.close()
        return ok
    except Exception:  # noqa: BLE001
        return False


def split_exam(label: str) -> tuple[str, str]:
    """「宅建R3-12月」→（宅建, 2021本試(12月)）。「応用情報R4春」→（応用情報, 2022本試(春)）"""
    t = _n(label).strip()
    m = re.match(r"^(.*?)[\s_・-]*(令和|平成|R|H)\s*(\d{1,2}|元)(.*)$", t)
    if not m:
        m2 = re.match(r"^(.*?)[\s_・-]*((?:19|20)\d\d)年?(.*)$", t)
        if not m2:
            return t, ""
        exam, year, rest = m2.group(1), int(m2.group(2)), m2.group(3)
    else:
        exam, era, n, rest = m.group(1), m.group(2), m.group(3), m.group(4)
        year = ERA[era] + (1 if n == "元" else int(n))
    rest = rest.strip(" -_・年度")
    return exam.strip(" -_・") or t, f"{year}本試" + (f"({rest})" if rest else "")


def _answer(text: str) -> str:
    t = _n(text)
    m = re.search(r"正解\s*[はがの]?\s*[:：]?\s*([1-5ア-オa-e](?:\s*[・,、と及び]\s*[1-5ア-オa-e])*)", t)
    if not m:
        m = re.match(r"^\s*[【\[]?\s*([1-5ア-オa-e](?:\s*[・,、]\s*[1-5ア-オa-e])*)\s*[】\]]?(?:[\s(（。．.:：]|$)", t)
    return re.sub(r"\s", "", m.group(1)) if m else ""


LIMB = re.compile(r"(?:^|(?<=[。．\s]))(?:肢|選択肢)\s*([1-5１-５ア-オ])\s*[:：は）)]?\s*")


def _expl(text: str) -> str:
    """「肢1：…。肢2：…」を1行ずつ「1：…」にする（選択肢ごとの解説として読めるように）"""
    if len(LIMB.findall(text)) < 2:
        return text
    return LIMB.sub(lambda m: "\n" + _n(m.group(1)) + "：", text).strip()


def _unit_name(ref: str, theme: str) -> str:
    r = re.sub(r"[【\[].*?[】\]]", "", _s(ref)).strip(" _")
    if r:
        return r
    return re.split(r"[（(]", _s(theme))[0].strip() or "その他"


def _find_header(ws):
    for r, row in enumerate(ws.iter_rows(min_row=1, max_row=12, values_only=True), start=1):
        heads = [_n(_s(c)) for c in row]
        cmap, used = {}, set()
        for key, al in COLS.items():
            for j, h in enumerate(heads):
                if j not in used and h and any(a in h for a in al) and not (key == "no" and "問題" in h):
                    cmap[key] = j
                    used.add(j)
                    break
        if {"exam", "no", "stem", "ans"} <= set(cmap):
            return r, cmap
    return None, None


def _sheet_text(wb, name: str, limit: int = 30000) -> str:
    if not name or name not in wb.sheetnames:
        return ""
    out = []
    for row in wb[name].iter_rows(values_only=True):
        cells = [_s(c) for c in row if _s(c)]
        if cells:
            out.append(" ｜ ".join(cells))
        if sum(map(len, out)) > limit:
            break
    return "\n".join(out)[:limit]


def read_log(path: Path) -> tuple[dict, list[str]]:
    """→ {試験: {"rows": [...], "units": {単元: 参照シート}}}, 報告"""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[LOG_SHEET]
    hr, cmap = _find_header(ws)
    if hr is None:
        return {}, [f"{path.name}: 過去問ログの見出し（試験・年度／問／問題文／正解）が見つかりません"]
    exams: dict = {}
    skipped: dict = {}
    cur = ""
    g = lambda row, k: _s(row[cmap[k]]) if k in cmap and cmap[k] < len(row) else ""  # noqa: E731
    for row in ws.iter_rows(min_row=hr + 1, values_only=True):
        if g(row, "exam"):
            cur = g(row, "exam")
        no, stem, ans = g(row, "no"), g(row, "stem"), g(row, "ans")
        if not cur or not (no or stem):
            continue
        exam, src = split_exam(cur)
        e = exams.setdefault(exam, {"rows": [], "units": {}})
        if SUMMARY_ONLY.search(stem) or len(OPT_MARK.findall(_n(stem))) < 2:
            skipped[exam] = skipped.get(exam, 0) + 1
            continue
        unit = _unit_name(g(row, "ref"), g(row, "theme"))
        e["units"].setdefault(unit, g(row, "ref"))
        num = re.sub(r"^問\s*", "", _n(no))
        e["rows"].append({"src": f"{src} 問{num}".strip(), "stem": stem, "ans": _answer(ans), "expl": _expl(ans),
                          "theme": g(row, "theme"), "unit": unit})
    for ex, e in exams.items():
        e["ctx"] = {u: _sheet_text(wb, ref) for u, ref in e["units"].items()}
    wb.close()
    rep = [f"{path.name}: {ex} 出題できる {len(e['rows'])} 問"
           + (f"・要約だけで出題できない {skipped[ex]} 問（問題文と選択肢をログに入れると出題できます）" if skipped.get(ex) else "")
           for ex, e in exams.items()]
    return exams, rep


def write_notebook(exam: str, e: dict, out: Path) -> None:
    """医学の学習ノートと同じ形（問題解説＋講義スライドまとめ）で書く"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "問題解説"
    ws.append(["出典", "問題文・選択肢", "解答", "解説", "確度・備考", "関連知識まとめ", "進捗単元"])
    order = list(dict.fromkeys(r["unit"] for r in e["rows"]))
    lid = {u: f"L{i}" for i, u in enumerate(order, start=1)}
    for r in e["rows"]:
        ws.append([r["src"], r["stem"], r["ans"], r["expl"], "", r["theme"], lid[r["unit"]]])
    wl = wb.create_sheet("講義スライドまとめ")
    wl.append(["No", "分野", "タイトル", "担当", "内容"])
    for u in order:
        wl.append([lid[u], exam, u, "", e.get("ctx", {}).get(u, "")])
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)


def expand(notes: dict, cache_dir: Path, report: list | None = None) -> dict:
    """notes（科目 → パス）のうち過去問ログのあるファイルを、試験ごとのノートに置き換える。
    作ったノートは .cache/shikaku/ に置き、元のファイルが変わらなければ作り直さない"""
    out = {}
    gen = Path(cache_dir) / "shikaku"
    for subj, p in notes.items():
        p = Path(p)
        if not has_log(p):
            out[subj] = p
            continue
        h = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        stamp = gen / f"{subj}.json"
        try:
            old = json.loads(stamp.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            old = {}
        if old.get("h") == h and all((gen / f).exists() for f in old.get("files", {}).values()):
            files, rep = old["files"], old.get("report", [])
        else:
            exams, rep = read_log(p)
            files = {}
            for ex, e in exams.items():
                if not e["rows"]:
                    continue
                f = f"{re.sub(r'[\\/:*?\"<>|]', '_', ex)}_学習ノート.xlsx"
                write_notebook(ex, e, gen / f)
                files[ex] = f
            gen.mkdir(parents=True, exist_ok=True)
            stamp.write_text(json.dumps({"h": h, "files": files, "report": rep}, ensure_ascii=False), "utf-8")
        for ex, f in files.items():
            if ex in out or ex in notes:
                rep = rep + [f"{p.name}: {ex} はほかのノートにもあるので、こちらは使いません"]
                continue
            out[ex] = gen / f
        for line in rep:
            print("  " + line)
            if report is not None:
                report.append(line)
    return out


if __name__ == "__main__":  # 確かめる用: python tools/shikaku.py 法律系資格_学習まとめ.xlsx
    import sys
    for a in sys.argv[1:]:
        ex, rep = read_log(Path(a))
        print("\n".join(rep))
        for name, e in ex.items():
            for r in e["rows"][:3]:
                print(" ", name, r["src"], r["unit"], "正解", r["ans"], "|", r["stem"][:40].replace("\n", " "))
