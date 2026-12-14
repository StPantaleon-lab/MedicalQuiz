"""資料群（スライド参照・家のサーバーの資料など）の設定・取得・科目の自動割当。

設定は .env に書く（共有リンクやパスワードを公開リポジトリに入れないため）:

  # スライド参照（Google Drive の一番上のフォルダ1つ。下に科目ごとのフォルダがあってよい）
  SLIDES_ROOT=https://drive.google.com/drive/folders/xxxx

  # ほかの資料群（名前=リンク を ; で区切る。名前がサイトのボタン名になる）
  RESOURCES="教科書=https://home.tail1234.ts.net/s/AbCdEf;過去資料=~/Nextcloud/医学資料"

リンクに使えるもの:
  - Nextcloud の共有リンク  https://ホスト/s/トークン  （パスワード付きなら  リンク|パスワード）
  - WebDAV                  webdav:https://ユーザー:パスワード@ホスト/remote.php/dav/files/ユーザー/フォルダ
  - 手元のフォルダ          /home/…/Nextcloud/医学資料 や ~/… （Nextcloud のデスクトップ同期など。いちばん確実）
  - Nextcloud にログインして開いたフォルダのアドレス  http://ホスト/index.php/f/372/
                            → 後ろに  |ユーザー名:アプリパスワード  を付ける（アプリパスワードは Nextcloud の
                              設定 → セキュリティ → 「アプリパスワード」で作る。ログインパスワードは使わない）
  - Google Drive のフォルダ https://drive.google.com/drive/folders/…

リンクの後ろに | で区切って書ける追加の指定（順不同）:
  パスワード              Nextcloud の共有リンクのパスワード
  保存=auto|kv|r2|pages|link   サイトでの見せ方（既定 auto）
      kv    … ファイル全体を Worker（KV。無料枠は全体で 1GB）に置く
      r2    … ファイル全体を Cloudflare R2 に置く（R2_BUCKET を設定したとき。合計 R2_MAX_GB まで）
      pages … 問題と対応づいたページ（と 📌 したページ）の前後だけを置く。ほかのページは「元ファイルで開く」
      link  … 何も置かない。「元ファイルで開く」だけ（開けるのはそのリンクの権限がある人）
      auto  … 小さいもの（RESOURCE_KV_MB 以下）は kv、大きいものは r2（上限内なら）、それも無理なら pages
  開く=https://…{path}    「元ファイルで開く」のリンク（{path} にフォルダからの相対パスが入る）。
                          Nextcloud の共有リンク・WebDAV は自動で作るので不要。手元のフォルダのときに使う
  例: RESOURCES="教科書=~/Nextcloud/教科書|保存=pages|開く=https://home.tail1234.ts.net/remote.php/webdav/教科書/{path}"

取得した資料は resources/〔資料群の名前〕/ に置き、publish のたびに変わった分だけ取り直す。
家のサーバーに届かないとき（Tailscale が切れている・サーバーが止まっている）は、前回取った分をそのまま使う。
サイトを見る人は家のサーバーには繋がない（publish のときに Worker に PDF を置き、そこから表示する）。

使い方: python tools/resources.py sync [--refresh] [--refetch 名前の一部;…]
"""
from __future__ import annotations

import netfix  # noqa: F401,E402  名前解決（DNS）の一時的な失敗に強くする
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent)
SLIDES = "slides"            # スライド参照の資料群の key
STORES = ("auto", "kv", "r2", "pages", "link")
EXTS = {".pdf", ".pptx", ".ppt", ".odp", ".docx", ".doc", ".odt", ".rtf", ".xlsx", ".xlsm", ".xls", ".ods", ".csv",
        ".txt", ".md"}


@dataclass
class Group:
    key: str          # 資料群の識別子（slides／r_xxxxxxxx）
    name: str         # サイトのボタン名
    url: str
    password: str = ""
    dir: Path | None = None   # 手元の置き場所
    store: str = "auto"       # サイトでの見せ方（auto／kv／r2／pages／link）
    open_tmpl: str = ""       # 「元ファイルで開く」のリンクのひな形（{path}）

    @property
    def kind(self) -> str:
        u = self.url
        if "drive.google.com" in u:
            return "gdrive"
        if u.startswith("webdav:"):
            return "webdav"
        if re.match(r"https?://.+?/(?:index\.php/)?f/\d+/?", u):
            return "nextcloud_f"           # Nextcloud にログインして開いたフォルダのアドレス（共有リンクではない）
        if re.match(r"https?://", u):
            return "nextcloud" if re.search(r"/(?:index\.php/)?s/[A-Za-z0-9]+/?$", u) else "webdav"
        return "local"


def group_key(name: str) -> str:
    return "r_" + hashlib.sha1(name.encode()).hexdigest()[:8]


def groups(env=os.environ) -> list[Group]:
    """.env の SLIDES_ROOT / RESOURCES から資料群の一覧。スライド参照は常に先頭（資料が無くても）。"""
    root = Path(env.get("SLIDES_DIR", "") or (ROOT / "slides"))
    sl = Group(SLIDES, env.get("SLIDES_LABEL", "") or "スライド参照", env.get("SLIDES_ROOT", "").strip(), dir=root)
    sl.store = (env.get("SLIDES_STORE", "") or "auto").strip().lower()
    out = [sl]
    for ent in re.split(r"[;\n]", env.get("RESOURCES", "") or ""):
        ent = ent.strip()
        if not ent or "=" not in ent:
            continue
        name, rest = (x.strip() for x in ent.split("=", 1))
        url, *opts = (x.strip() for x in rest.split("|"))
        pw, store, tmpl = "", "auto", ""
        for o in opts:
            k, _, v = o.partition("=")
            if _ and k in ("保存", "store"):
                store = v.strip().lower()
            elif _ and k in ("開く", "open"):
                tmpl = v.strip()
            elif o.lower() in STORES:
                store = o.lower()
            elif o:
                pw = o
        if not name or not url:
            continue
        if store not in STORES:
            print(f"  ※ 資料群「{name}」: 保存={store} は使えません（{'/'.join(STORES)}）→ auto にします")
            store = "auto"
        g = Group(group_key(name), name, url, pw, store=store, open_tmpl=tmpl)
        g.dir = Path(os.path.expanduser(url)) if g.kind == "local" else ROOT / "resources" / safe_name(name)
        out.append(g)
    return out


def safe_name(s: str) -> str:
    return re.sub(r"[\\/:*?\"<>|\s]+", "_", s).strip("_") or "group"


# ------------------------------------------------------------------ 取得
class _KeepMethod(urllib.request.HTTPRedirectHandler):
    """リダイレクト（http→https・末尾の / など）でも PROPFIND のまま追う。標準のままだと GET に変わり、サーバーが 405 を返す。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code not in (301, 302, 303, 307, 308):
            return None
        h = {k: v for k, v in req.header_items() if k.lower() not in ("host",)}
        new = urllib.request.Request(newurl, data=req.data, headers=h, method=req.get_method())
        if urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)         # 別のホストには認証情報を送らない
        return new


NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}), _KeepMethod)   # 家のサーバーへはプロキシを通さない


def _req(url: str, method="GET", auth=None, data=None, headers=None, timeout=60):
    h = dict(headers or {})
    if auth:
        h["Authorization"] = "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    return NO_PROXY.open(urllib.request.Request(url, data=data, method=method, headers=h), timeout=timeout)


def _split_auth(url: str):
    """https://user:pass@host/… → (https://host/…, (user, pass))"""
    p = urllib.parse.urlsplit(url)
    if p.username is None:
        return url, None
    netloc = p.hostname + (f":{p.port}" if p.port else "")
    return urllib.parse.urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment)), (
        urllib.parse.unquote(p.username), urllib.parse.unquote(p.password or ""))


def dav_base(g: Group):
    """→ [(WebDAV の基点 URL, 認証)] 試す順"""
    if g.kind == "nextcloud_f":
        return [(_nc_folder(g), _nc_auth(g))]
    if g.kind == "nextcloud":
        m = re.match(r"(https?://.+?)/(?:index\.php/)?s/([A-Za-z0-9]+)/?$", g.url)
        host, tok = m.group(1), m.group(2)
        return [(f"{host}/public.php/dav/files/{tok}/", ("anonymous", g.password) if g.password else None),
                (f"{host}/public.php/webdav/", (tok, g.password))]
    url, auth = _split_auth(g.url[len("webdav:"):] if g.url.startswith("webdav:") else g.url)
    return [(url.rstrip("/") + "/", auth)]


def _nc_auth(g: Group):
    u, _, pw = g.password.partition(":")
    return (u, pw) if u and pw else None


def _nc_folder(g: Group) -> str:
    """…/index.php/f/372/ ＋ ユーザー名:アプリパスワード → …/remote.php/dav/files/ユーザー/フォルダ/ （ID からパスを引く）"""
    m = re.match(r"(https?://.+?)/(?:index\.php/)?f/(\d+)", g.url)
    host, fid = m.group(1), m.group(2)
    auth = _nc_auth(g)
    if not auth:
        raise urllib.error.URLError("このリンクはログインが必要です。リンクの後ろに |ユーザー名:アプリパスワード を付けてください")
    cache = g.dir / ".dav_base" if g.dir else None
    body = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns"><d:prop>'
            b'<nc:meta-path-for-user/></d:prop></d:propfind>')
    try:
        with _req(f"{host}/remote.php/dav/meta/{fid}", "PROPFIND", auth, body, {"Depth": "0", "Content-Type": "application/xml"}, 15) as r:
            root = ET.fromstring(r.read())
        path = root.findtext(".//{http://nextcloud.org/ns}meta-path-for-user") or ""
        if not path:
            raise urllib.error.URLError("フォルダの場所を取得できませんでした（Nextcloud 17 以降が必要です）")
        base = f"{host}/remote.php/dav/files/{urllib.parse.quote(auth[0])}{urllib.parse.quote(path.rstrip('/'))}/"
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(base, "utf-8")
        return base
    except urllib.error.URLError:
        raise
    except urllib.error.HTTPError:
        raise


NS = {"d": "DAV:"}
PROPFIND = b"""<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getetag/>
<d:getcontentlength/><d:getlastmodified/></d:prop></d:propfind>"""


def propfind(url: str, auth, timeout=30, final: list | None = None) -> list[dict]:
    with _req(url, "PROPFIND", auth, PROPFIND, {"Depth": "1", "Content-Type": "application/xml"}, timeout) as r:
        if final is not None:
            final.append(r.geturl())          # リダイレクトされたときの最終の URL
        root = ET.fromstring(r.read())
    out = []
    for resp in root.findall("d:response", NS):
        href = urllib.parse.unquote(resp.findtext("d:href", "", NS))
        prop = resp.find("d:propstat/d:prop", NS)
        if prop is None:
            continue
        out.append({"href": href, "dir": prop.find("d:resourcetype/d:collection", NS) is not None,
                    "etag": (prop.findtext("d:getetag", "", NS) or "").strip('"'),
                    "size": int(prop.findtext("d:getcontentlength", "0", NS) or 0),
                    "mtime": prop.findtext("d:getlastmodified", "", NS) or ""})
    return out


def reachable(g: Group, timeout=8) -> tuple[str, tuple | None, str]:
    """→ (使える基点 URL, 認証, エラー文)。届かなければ基点は ""。"""
    err, hint_http = "", False
    try:
        bases = dav_base(g)
    except urllib.error.HTTPError as e:
        why = "ユーザー名かアプリパスワードが違う" if e.code in (401, 403) else "リンクが違う（フォルダが見つからない）" if e.code == 404 else "サーバーのエラー"
        return "", None, f"HTTP {e.code}（{why}）[{g.url}]"
    except urllib.error.URLError as e:
        bases = []
        err = str(getattr(e, "reason", e))
        if "ログイン" in err or "Nextcloud 17" in err:
            return "", None, err
    for base, auth in bases:
        try:
            fin: list = []
            propfind(base, auth, timeout, fin)
            if fin and fin[0].rstrip("/") != base.rstrip("/"):
                base = fin[0].rstrip("/") + "/"
            return base, auth, ""
        except urllib.error.HTTPError as e:
            why = ("パスワードが違う・共有が切れた" if e.code in (401, 403) else "リンクが違う" if e.code == 404 else
                   "このアドレスは WebDAV を受け付けていません。Nextcloud の共有リンクか WebDAV のアドレスか、リンクを確認してください" if e.code in (405, 501)
                   else "サーバーのエラー")
            err = f"HTTP {e.code}（{why}）[{e.geturl()}]"
            if e.code in (404, 405, 501):
                hint_http = True
        except Exception as e:  # noqa: BLE001
            err = str(getattr(e, "reason", e))
    host = urllib.parse.urlsplit(g.url.replace("webdav:", "")).hostname or ""
    hint = ""
    if hint_http:       # サーバーには届いている（Tailscale は関係ない）
        return "", None, err
    if "Name or service not known" in err or "nodename nor servname" in err or "getaddrinfo" in err or "Temporary failure in name resolution" in err:
        hint = "（名前が引けません。Tailscale が切れているか、MagicDNS が効いていません。リンクのホスト名を 100.x.x.x の IP にすると確実です）"
    elif host.startswith("100.") or host.endswith(".ts.net"):
        hint = "（Tailscale 経由のサーバーです。このパソコンで tailscale up しているか、家のサーバーが起きているか確認してください）"
    return "", None, err + hint


def tailscale_state() -> str:
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5)
        return json.loads(r.stdout).get("BackendState", "") if r.returncode == 0 else "停止"
    except Exception:  # noqa: BLE001
        return ""


def sync_dav(g: Group, refresh=False, refetch=(), budget_min=20, max_mb=200) -> str:
    """変わったファイルだけ取る。一覧を最後まで取れたときだけ、相手で消えたファイルを手元からも消す。→ 結果の1行"""
    base, auth, err = reachable(g)
    if not base:
        have = sum(1 for _ in g.dir.rglob("*") if _.is_file() and not _.name.startswith(".")) if g.dir.exists() else 0
        st = tailscale_state()
        return (f"届きません: {err}" + (f"（Tailscale: {st}）" if st and st != "Running" else "")
                + f" → 前回取り込んだ {have} 個をそのまま使います")
    g.dir.mkdir(parents=True, exist_ok=True)
    man_p = g.dir / ".res_manifest.json"
    try:
        man = json.loads(man_p.read_text("utf-8"))
    except (OSError, ValueError):
        man = {}
    base_path = urllib.parse.urlsplit(base).path
    seen, todo, complete = set(), [], True
    t0 = time.time()
    stack, visited = [base], set()
    while stack:
        u = stack.pop()
        here = urllib.parse.unquote(urllib.parse.urlsplit(u).path).rstrip("/")
        if here in visited:
            continue
        visited.add(here)
        try:
            items = propfind(u, auth)
        except Exception as e:  # noqa: BLE001
            print(f"  ※ 「{g.name}」{u}: 一覧を取れませんでした（{e}）")
            complete = False
            continue
        for it in items:
            rel = it["href"][len(base_path):] if it["href"].startswith(base_path) else it["href"].lstrip("/")
            rel = rel.strip("/")
            if not rel or rel.startswith(".") or "/." in rel:
                continue
            if it["dir"]:
                if it["href"].rstrip("/") != here and it["href"].rstrip("/") not in visited and rel.count("/") < 8:
                    stack.append(urllib.parse.urljoin(base, urllib.parse.quote(rel) + "/"))
                continue
            if Path(rel).suffix.lower() not in EXTS:
                continue
            seen.add(rel)
            if it["size"] > max_mb * 1048576:
                print(f"  ※ 「{g.name}」{rel}: {it['size'] // 1048576}MB は大きすぎるので取りません（RESOURCE_MAX_MB={max_mb}）")
                continue
            dest = g.dir / rel
            old = man.get(rel) or {}
            again = refresh or any(p and p in rel for p in refetch)
            if not again and dest.exists() and old.get("etag") == it["etag"] and old.get("size") == it["size"]:
                continue
            todo.append((rel, it))
    n_ok = n_ng = 0
    for rel, it in todo:
        if time.time() - t0 > budget_min * 60:
            print(f"  ※ 「{g.name}」: 時間の上限（{budget_min} 分）になったので、残り {len(todo) - n_ok - n_ng} 個は次回に取ります")
            complete = False
            break
        dest = g.dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name("." + dest.name + ".part")
        try:
            with _req(urllib.parse.urljoin(base, urllib.parse.quote(rel)), auth=auth, timeout=120) as r, tmp.open("wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
            tmp.replace(dest)
            man[rel] = {"etag": it["etag"], "size": it["size"], "mtime": it["mtime"]}
            n_ok += 1
        except Exception as e:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            print(f"  ※ 「{g.name}」{rel}: 取れませんでした（{e}）→ 次回もう一度")
            n_ng += 1
    n_del = 0
    if complete:     # 一覧を最後まで取れたときだけ、相手で消えたものを消す（届かない・途中で切れたときは消さない）
        for rel in [r for r in man if r not in seen]:
            (g.dir / rel).unlink(missing_ok=True)
            man.pop(rel, None)
            n_del += 1
    man_p.write_text(json.dumps(man, ensure_ascii=False), "utf-8")
    return f"取得 {n_ok} 個・変わらず {len(seen) - n_ok - n_ng} 個" + (f"・失敗 {n_ng} 個" if n_ng else "") + (f"・削除 {n_del} 個" if n_del else "")


def sync_gdrive(g: Group, dest: Path, refresh=False, refetch="") -> str:
    """Drive は時間がかかるので、前回から SLIDES_CHECK_HOURS（既定6）時間以内なら確認しない。"""
    stamp = dest / ".drive_checked"
    hours = float(os.environ.get("SLIDES_CHECK_HOURS", "6") or 6)
    if not refresh and not refetch and stamp.exists() and time.time() - stamp.stat().st_mtime < hours * 3600:
        # 取れなかったファイルは「取り直す」の指定でだけ取り直す（毎時のやり直しはしない）
        return f"{int((time.time() - stamp.stat().st_mtime) // 60)} 分前に確認済みなので省きます（--refresh-slides で今すぐ確認）"
    dest.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(ROOT / "tools" / "gdrive_fetch.py"), g.url, str(dest)] + (["--refresh"] if refresh else []) \
        + (["--refetch", refetch] if refetch else [])
    r = subprocess.run(cmd, timeout=3600)
    if r.returncode == 0:
        stamp.touch()
        return "確認しました"
    return "取得に失敗しました（上のエラー文を確認）"


def sync_all(refresh=False, refetch="") -> None:
    pats = [p for p in re.split(r"[;,]", refetch or "") if p]
    budget = float(os.environ.get("RESOURCE_SYNC_MIN", "20") or 20)
    max_mb = float(os.environ.get("RESOURCE_MAX_MB", "200") or 200)
    for g in groups():
        if not g.url:
            continue
        t = time.time()
        if g.key == SLIDES:
            msg = sync_gdrive(g, g.dir / "_root", refresh, refetch) if g.kind == "gdrive" else \
                "SLIDES_ROOT は Google Drive のフォルダのリンクにしてください"
        elif g.kind == "gdrive":
            msg = sync_gdrive(g, g.dir, refresh, refetch)
        elif g.kind == "local":
            msg = f"手元のフォルダをそのまま使います（{g.dir}）" if g.dir.is_dir() else f"フォルダが見つかりません: {g.dir}"
        else:
            msg = sync_dav(g, refresh, pats, budget, max_mb)
        print(f"資料群「{g.name}」: {msg}（{time.time() - t:.0f} 秒）")


# ------------------------------------------------------------------ 科目の自動割当
def _nm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"[（(]([^）)]*)[）)]", r"\1", s)         # 社会医学（公衆衛生学）→ 社会医学公衆衛生学
    s = re.sub(r"(?:前期|後期|講義|資料|配布|配付|スライド|_)", "", s)
    return re.sub(r"[\s・･\-_/,，、.。]+", "", s)


def path_subject(rel: str, subjects: list[str]) -> tuple[str, str]:
    """パスのフォルダ名・ファイル名から科目を推定 → (科目, 根拠) 。上のフォルダから順に見る。"""
    parts = [p for p in rel.split("/") if p and p != "_root"]
    ns = {s: _nm(s) for s in subjects}
    for depth, seg in enumerate(parts):
        n = _nm(Path(seg).stem if depth == len(parts) - 1 else seg)
        if len(n) < 2:
            continue
        exact = [s for s, x in ns.items() if x == n]
        if len(exact) == 1:
            return exact[0], f"フォルダ名「{seg}」" if depth < len(parts) - 1 else f"ファイル名「{seg}」"
        part = [s for s, x in ns.items() if len(x) >= 2 and (x in n or n in x)]
        if len(part) == 1:
            return part[0], f"フォルダ名「{seg}」" if depth < len(parts) - 1 else f"ファイル名「{seg}」"
        if len(part) > 1:          # 「成長と発達」が「成長と発達」「成長と発達_後期」の両方に当たる → 一番近い名前
            part.sort(key=lambda s: abs(len(ns[s]) - len(n)))
            if abs(len(ns[part[0]]) - len(n)) < abs(len(ns[part[1]]) - len(n)):
                return part[0], f"フォルダ名「{seg}」"
    return "", ""


def auto_assign(files: list, subjects: list[str], profiles: dict[str, str]) -> dict:
    """files: SlideFile（rel・pages を使う）→ {rel: (科目, 根拠)}。
    1) フォルダ名・ファイル名 2) 内容（その科目に割り当たった資料とノートの文字に近いか） 3) 同じフォルダの多数派"""
    import slides as SL
    out: dict = {}
    for f in files:
        s, why = path_subject(f.rel, subjects)
        if s:
            out[f.rel] = (s, why)
    # 科目の「らしさ」: 名前で決まった資料＋ノートの文字
    texts = {s: (profiles.get(s, "") + " " + " ".join(" ".join(f.pages)[:20000] for f in files
                                                       if out.get(f.rel, ("",))[0] == s))[:400000] for s in subjects}
    texts = {s: t for s, t in texts.items() if len(t.strip()) > 200}
    if texts:
        tf = SL.Tfidf([SL._grams(t) for t in texts.values()])
        vec = {s: tf.vec(SL._grams(t)) for s, t in texts.items()}
        for f in files:
            if f.rel in out:
                continue
            body = " ".join(f.pages)[:30000]
            if len(body.strip()) < 50:
                continue
            fv = tf.vec(SL._grams(f.rel + " " + body))
            sc = sorted(((SL._cos(fv, v), s) for s, v in vec.items()), reverse=True)
            # はっきり近いときだけ（ノートにない分野の資料を、近いだけの科目に入れない）
            if sc and sc[0][0] >= float(os.environ.get("RESOURCE_AUTO_MIN", "0.15")) and (len(sc) == 1 or sc[0][0] >= sc[1][0] * 1.5):
                out[f.rel] = (sc[0][1], f"内容（類似度 {sc[0][0]:.2f}）")
    # 同じフォルダの多数派に合わせる（フォルダの資料の6割以上・2個以上が同じ科目のときだけ。1個だけ当たったフォルダ全体を引っ張らない）
    by_dir: dict = {}
    for f in files:
        d = f.rel.rsplit("/", 1)[0] if "/" in f.rel else ""
        by_dir.setdefault(d, []).append(f.rel)
    for d, rels in by_dir.items():
        got = [out[r][0] for r in rels if r in out]
        if not got:
            continue
        top = max(set(got), key=got.count)
        if got.count(top) >= 2 and got.count(top) >= 0.6 * len(rels):
            for r in rels:
                if r not in out:
                    out[r] = (top, f"同じフォルダの多数派（{d or '一番上'}）")
    return out


def effective(assign: dict, g: str, rel: str, auto: str) -> str:
    """サイトでの手動割当（ファイル単位 > 深いフォルダ > 浅いフォルダ）> 自動。「-」は除外。"""
    if f"{g}:{rel}" in assign:
        return assign[f"{g}:{rel}"]
    parts = rel.split("/")[:-1]
    for i in range(len(parts), 0, -1):
        k = f"{g}:{'/'.join(parts[:i])}/"
        if k in assign:
            return assign[k]
    return auto


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["sync", "list"])
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--refetch", default="")
    a = ap.parse_args()
    if a.cmd == "sync":
        sync_all(a.refresh, a.refetch)
    else:
        for g in groups():
            print(g.key, g.name, g.kind, g.dir, g.url[:60])


# ------------------------------------------------------------------ 元ファイルのリンク・抜粋 PDF
def src_url(g: Group, rel: str) -> str:
    """「元ファイルで開く」のリンク（認証情報は入れない。開けるのはそのフォルダの権限がある人）。作れないときは ""。"""
    q = urllib.parse.quote(rel)
    if g.open_tmpl:
        return g.open_tmpl.replace("{path}", q)
    u = g.url
    if g.kind == "nextcloud":
        m = re.match(r"(https?://[^/]+(?:/[^?#]*?)?)/(?:index\.php/)?s/([A-Za-z0-9]+)", u)
        if m:
            d, _, n = rel.rpartition("/")
            return (f"{m.group(1)}/index.php/s/{m.group(2)}/download?path={urllib.parse.quote('/' + d)}"
                    f"&files={urllib.parse.quote(n)}")
    if g.kind == "nextcloud_f":
        try:
            base = (g.dir / ".dav_base").read_text("utf-8")
        except OSError:
            return ""
        return base + q          # ログインした人だけが開ける（ブラウザで Nextcloud にログイン済みならそのまま開く）
    if g.kind == "webdav":
        sp = urllib.parse.urlsplit(u[7:] if u.startswith("webdav:") else u)
        host = sp.hostname + (f":{sp.port}" if sp.port else "")
        return urllib.parse.urlunsplit((sp.scheme, host, sp.path.rstrip("/") + "/" + q, "", ""))
    return ""


def page_ranges(pages) -> list:
    """{1,2,3,7} → [[1,3],[7,7]]"""
    out = []
    for p in sorted(pages):
        if out and p == out[-1][1] + 1:
            out[-1][1] = p
        else:
            out.append([p, p])
    return out


def make_excerpt(pdf: Path, pages: set, out: Path) -> Path:
    """必要なページだけ中身を入れた PDF。ページ数・ページ番号は元のまま（ほかのページは白紙）なので、関連ページの番号がそのまま使える。"""
    import fitz   # PyMuPDF
    src = fitz.open(pdf)
    dst = fitz.open()
    n = len(src)
    pages = {p for p in pages if 1 <= p <= n} or {1}
    for a, b in page_ranges([p for p in pages if 1 <= p <= n]) + [[n + 1, n + 1]]:
        while len(dst) < a - 1:         # 間のページは同じ大きさの白紙
            r = src[len(dst)].rect
            dst.new_page(width=r.width, height=r.height)
        if a <= n:
            dst.insert_pdf(src, from_page=a - 1, to_page=b - 1)
    out.parent.mkdir(parents=True, exist_ok=True)
    dst.save(out, garbage=3, deflate=True)
    return out


# ------------------------------------------------------------------ 表（Excel・CSV）をサイトで表として見せるためのデータ
TABLE_EXT = (".xlsx", ".xlsm", ".csv", ".tsv")


def _cell_text(c) -> str:
    v = c.value
    if v is None:
        return ""
    fmt = getattr(c, "number_format", "") or ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        if "%" in fmt:
            return f"{v * 100:.{max(0, fmt.count('0') - 1)}f}%"
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return f"{v:.6g}" if isinstance(v, float) else str(v)
    if hasattr(v, "isoformat"):
        s = v.isoformat()
        return s[:10] if s.endswith("T00:00:00") or len(s) > 10 and s[10:] == "T00:00:00" else s.replace("T", " ")[:16]
    return str(v)[:1000]


def make_table(path: Path, max_rows: int = 5000, max_cols: int = 120) -> dict:
    """{"sheets": [{"name", "rows": [[文字…]…], "merges": [[r1, c1, r2, c2]…], "w": [列幅…]}]}（行・列は 0 始まり）"""
    path = Path(path)
    sheets = []
    if path.suffix.lower() in (".csv", ".tsv"):
        import csv
        raw = path.read_bytes()
        for enc in ("utf-8-sig", "cp932", "utf-8"):
            try:
                txt = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        rows = [r[:max_cols] for r in csv.reader(txt.splitlines(), delimiter="\t" if path.suffix.lower() == ".tsv" else ",")][:max_rows]
        sheets.append({"name": path.stem[:40], "rows": rows, "merges": [], "w": []})
        return {"sheets": sheets}
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        nr, nc = min(ws.max_row or 0, max_rows), min(ws.max_column or 0, max_cols)
        rows = []
        for r in ws.iter_rows(min_row=1, max_row=nr, max_col=nc):
            rows.append([_cell_text(c) for c in r])
        while rows and not any(rows[-1]):       # 末尾の空行
            rows.pop()
        width = max((max((i + 1 for i, x in enumerate(r) if x), default=0) for r in rows), default=0)
        rows = [r[:width] for r in rows]
        merges = [[m.min_row - 1, m.min_col - 1, m.max_row - 1, m.max_col - 1] for m in ws.merged_cells.ranges
                  if m.min_row <= len(rows) and m.min_col <= width]
        from openpyxl.utils import get_column_letter
        w = []
        for ci in range(width):
            d = ws.column_dimensions.get(get_column_letter(ci + 1))
            w.append(round(d.width, 1) if d is not None and d.width else 0)
        sheets.append({"name": ws.title, "rows": rows, "merges": merges, "w": w,
                       **({"cut": 1} if (ws.max_row or 0) > max_rows else {})})
    return {"sheets": sheets}
