// 医学クイズ API（Cloudflare Worker + D1 + KV）
//  - 進捗の同期（ユーザー名ごと。全員の進捗は互いに見られる）
//  - 「形式の不備」報告 → DeepSeek でその場で修正版を作る／手修正
//  - AIへの質問（科目の学習ノート全文を固定の前置きにしてキャッシュを効かせる）
//  - AI補足の保存
// 認証: サイトのパスワードから作ったトークン（X-Access）。管理用は Bearer ADMIN_TOKEN。

const MAX_FILE = 300 * 1048576, CHUNK = 20 * 1048576; // データ追加の1ファイルの上限（20MBずつに分けて送る）
const blobKeys = (id, n, f) => (f && f.parts > 1 ? [...Array(f.parts).keys()].map((k) => `contrib:${id}:${n}:${k}`) : [`contrib:${id}:${n}`]);
const JSON_H = { "content-type": "application/json; charset=utf-8" };
const now = () => Date.now();
const today = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10); // JST

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const cors = corsHeaders(req, env);
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
    try {
      let res;
      if (url.pathname.startsWith("/admin/")) res = await admin(req, env, url);
      else if (url.pathname.startsWith("/data/") && req.method === "GET") res = await siteData(env, url.pathname.slice(6));
      else if (url.pathname.startsWith("/api/")) res = await api(req, env, url);
      else res = json({ ok: true, name: "med-quiz-api" });
      for (const [k, v] of Object.entries(cors)) res.headers.set(k, v);
      return res;
    } catch (e) {
      const status = e.status || 500;
      return new Response(JSON.stringify({ error: e.message || String(e) }), { status, headers: { ...JSON_H, ...cors } });
    }
  },
};

async function linkInfo(u) {
  let target;
  try { target = new URL(u); } catch { throw fail(400, "URL が正しくありません"); }
  if (!/^https?:$/.test(target.protocol)) throw fail(400, "http(s) の URL だけです");
  const host = target.hostname;
  if (/^(localhost|127\.|10\.|192\.168\.|169\.254\.|0\.)/.test(host) || host.endsWith(".internal") || host.endsWith(".local")) throw fail(400, "このアドレスは使えません");
  const out = { url: target.href, title: "", thumb: "", site: host.replace(/^www\./, "") };
  if (!/\/wiki\//.test(target.pathname) && /\.(jpe?g|png|gif|webp|svg)(\?|$)/i.test(target.pathname)) { out.thumb = target.href; out.title = decodeURIComponent(target.pathname.split("/").pop()); return out; }
  // Wikimedia Commons のファイルページは API で確実に画像を取る
  const cm = host.endsWith("wikimedia.org") && target.pathname.match(/\/wiki\/(File:.+)$/);
  if (cm) {
    try {
      const api = `https://commons.wikimedia.org/w/api.php?action=query&format=json&prop=imageinfo&iiprop=url&iiurlwidth=640&titles=${encodeURIComponent(decodeURIComponent(cm[1]))}`;
      const j = await (await fetch(api, { headers: { "user-agent": "med-quiz-memo/1.0" } })).json();
      const pg = Object.values(j?.query?.pages || {})[0];
      out.thumb = pg?.imageinfo?.[0]?.thumburl || pg?.imageinfo?.[0]?.url || "";
      out.title = (pg?.title || decodeURIComponent(cm[1])).replace(/^File:/, "");
      if (out.thumb) return out;
    } catch (e) {}
  }
  try {
    const r = await fetch(target.href, { headers: { "user-agent": "Mozilla/5.0 (compatible; med-quiz-memo/1.0)", accept: "text/html,*/*" }, redirect: "follow" });
    const ct = r.headers.get("content-type") || "";
    if (ct.startsWith("image/")) { out.thumb = r.url; return out; }
    if (!ct.includes("html")) return out;
    const reader = r.body.getReader(); let html = "", n = 0; const dec = new TextDecoder();
    while (n < 400000) { const { done, value } = await reader.read(); if (done) break; n += value.length; html += dec.decode(value, { stream: true }); if (/<\/head>/i.test(html)) break; }
    reader.cancel().catch(() => {});
    const meta = (k) => { const m = html.match(new RegExp(`<meta[^>]+(?:property|name)=["']${k}["'][^>]*>`, "i")); const c = m && m[0].match(/content=["']([^"']+)["']/i); return c ? c[1] : ""; };
    const unesc = (t) => t.replace(/&amp;/g, "&").replace(/&quot;/g, '"').replace(/&#39;|&#039;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">");
    out.title = unesc(meta("og:title") || meta("twitter:title") || (html.match(/<title[^>]*>([^<]*)<\/title>/i) || [])[1] || "").trim().slice(0, 200);
    const img = meta("og:image") || meta("og:image:url") || meta("twitter:image") || meta("twitter:image:src");
    if (img) { try { out.thumb = new URL(unesc(img), r.url).href; } catch (e) {} }
    out.site = unesc(meta("og:site_name")) || out.site;
  } catch (e) { out.error = "ページを読めませんでした"; }
  return out;
}
// 単語帳（全員共通の用語集）。id は端末で作る文字列（seed は "g:…"、サイトで足したものは "u:…"）。
//   src = "seed"（publish で入れたもの・publish で更新される）／"user"（サイトで足した・直したもの。publish では上書きしない）
const GLOSS_SQL = "CREATE TABLE IF NOT EXISTS gloss (id TEXT PRIMARY KEY, term TEXT NOT NULL, en TEXT, aliases TEXT, kind TEXT, tags TEXT, short TEXT, body TEXT, refs TEXT, src TEXT, h TEXT, deleted INTEGER DEFAULT 0, by TEXT, updated INTEGER)";
let glossReady = false;
async function ensureGloss(env) { // 表を作る。前からある表には「英語・正式名称」の列（en）を足す
  if (glossReady) return;
  await env.DB.prepare(GLOSS_SQL).run();
  try { await env.DB.prepare("ALTER TABLE gloss ADD COLUMN en TEXT").run(); } catch {}
  glossReady = true;
}
const glossRow = (r) => ({ id: r.id, term: r.term, en: r.en || "", aliases: JSON.parse(r.aliases || "[]"), kind: r.kind || "", tags: JSON.parse(r.tags || "[]"), short: r.short || "", body: r.body || "", refs: JSON.parse(r.refs || "[]"), src: r.src, deleted: !!r.deleted, updated: r.updated || 0 });
const glossList = (v, n, len) => JSON.stringify((Array.isArray(v) ? v : String(v || "").split(/[、,，\n]/)).map((x) => String(x).trim()).filter(Boolean).slice(0, n).map((x) => x.slice(0, len)));
const SLIDE_NOTES_SQL = "CREATE TABLE IF NOT EXISTS slide_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, fid TEXT NOT NULL, page INTEGER, x REAL, y REAL, w REAL, h REAL, title TEXT, body TEXT, shared INTEGER DEFAULT 1, user TEXT, at INTEGER, updated INTEGER)";
// 科目データ（暗号化済み）を R2 から配る。名前に中身のハッシュが入っているので、ずっとキャッシュしてよい
const SITE_RE = /^s_[0-9a-f]{12}(?:\.\d+)?_[0-9a-f]{10}\.json$/;
async function siteData(env, name) {
  if (!env.R2 || !SITE_RE.test(name)) throw fail(404, "見つかりません");
  let o = await env.R2.get("site/" + name);
  if (!o) { // 目次と食い違ったとき（消えた・入れ替わり中）は、同じ科目の一番新しいファイルを返す（鍵は共通なので読める）
    const stem = name.replace(/_[0-9a-f]{10}\.json$/, "_");
    const r = await env.R2.list({ prefix: "site/" + stem, include: ["httpMetadata"] });
    const best = r.objects.sort((a, b) => b.uploaded - a.uploaded)[0];
    if (best) o = await env.R2.get(best.key);
    if (!o) throw fail(404, "科目データが見つかりません: " + name);
    return new Response(o.body, { headers: { "content-type": "application/json", "cache-control": "no-store" } });
  }
  return new Response(o.body, { headers: { "content-type": "application/json", "cache-control": "public, max-age=31536000, immutable" } });
}
function corsHeaders(req, env) {
  const origin = req.headers.get("origin") || "";
  const allowed = (env.ALLOWED_ORIGINS || "").split(",").map((s) => s.trim()).filter(Boolean);
  const ok = allowed.includes(origin) || /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin);
  return ok ? {
    "access-control-allow-origin": origin,
    "access-control-allow-methods": "GET,POST,PUT,DELETE,OPTIONS",
    "access-control-allow-headers": "content-type,x-access,x-user,x-pin,authorization",
    "access-control-max-age": "86400",
    vary: "origin",
  } : {};
}

const json = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: JSON_H });
const fail = (status, message) => Object.assign(new Error(message), { status });

async function sha256hex(s) {
  const b = await crypto.subtle.digest("SHA-256", typeof s === "string" ? new TextEncoder().encode(s) : s);
  return [...new Uint8Array(b)].map((x) => x.toString(16).padStart(2, "0")).join("");
}

async function auth(req, env) {
  const tok = req.headers.get("x-access") || "";
  const want = await kget(env, "cfg:access_hash");
  if (!want || !tok || (await sha256hex(tok)) !== want) throw fail(401, "パスワードが違うか、まだ publish されていません");
  const user = decodeURIComponent(req.headers.get("x-user") || "").trim();
  if (!user || user.length > 32 || /[\u0000-\u001f]/.test(user)) throw fail(400, "ユーザー名が不正です");
  return user;
}

// ====================================================================== API
async function api(req, env, url) {
  const user = await auth(req, env);
  const p = url.pathname.slice(4); // "/api" を除く
  const M = req.method;
  const rawUpload = (M === "PUT" && (/^\/contrib\/[0-9a-f]{12}\/\d+(?:\/\d+)?$/.test(p) || p === "/memofile")) || (M === "POST" && p === "/qimg"); // ファイル本体のアップロード（JSONではない）
  const body = (M === "POST" || M === "PUT") && !rawUpload ? await req.json().catch(() => ({})) : {};

  // ------------------------------------------------ PIN（ユーザー名の本人確認）
  const urow = await env.DB.prepare("SELECT * FROM users WHERE user = ?").bind(user).first();
  const ptok = req.headers.get("x-pin") || "";
  const pinState = async () => {
    if (!urow) return "none";
    if (urow.locked_until > now()) throw fail(429, "PIN を続けて間違えたため、しばらく使えません（15分後にやり直してください）");
    if (ptok && (await sha256hex(ptok)) === urow.pin_hash) {
      if (urow.fails) await env.DB.prepare("UPDATE users SET fails = 0 WHERE user = ?").bind(user).run();
      return "ok";
    }
    if (!ptok) return "bad";
    const f = urow.fails + 1;
    await env.DB.prepare("UPDATE users SET fails = ?, locked_until = ? WHERE user = ?")
      .bind(f >= 5 ? 0 : f, f >= 5 ? now() + 15 * 60e3 : 0, user).run();
    return "bad";
  };
  if (p === "/ping") return json({ ok: true, user, pin: await pinState() });
  if (p === "/pin" && M === "POST") { // 新規登録、または（現在の PIN が合えば）変更
    const st = await pinState();
    if (st === "bad") throw fail(403, "PIN が違います");
    const np = String(body.pin || "");
    if (!/^[0-9a-f]{64}$/.test(np)) throw fail(400, "PIN が不正です");
    await env.DB.prepare(
      "INSERT INTO users (user, pin_hash, at) VALUES (?1, ?2, ?3) ON CONFLICT(user) DO UPDATE SET pin_hash = ?2, fails = 0, locked_until = 0, at = ?3",
    ).bind(user, await sha256hex(np), now()).run();
    return json({ ok: true });
  }
  if ((await pinState()) !== "ok") throw Object.assign(fail(403, "このユーザー名の PIN が必要です"), { code: "pin" });


  // ------------------------------------------------ 進捗
  if (p === "/progress" && M === "GET") {
    const since = Number(url.searchParams.get("since") || 0);
    const { results } = await env.DB.prepare("SELECT user, qid, rec FROM progress WHERE last > ?").bind(since).all();
    const users = {};
    for (const r of results) (users[r.user] ||= {})[r.qid] = JSON.parse(r.rec);
    const reg = await env.DB.prepare("SELECT user FROM users").all();
    return json({ users, names: reg.results.map((r) => r.user), at: now() });
  }
  if (p === "/progress" && M === "POST") {
    const recs = body.records || {};
    const stmts = [];
    for (const [qid, rec] of Object.entries(recs).slice(0, 2000)) {
      if (!rec || typeof rec !== "object") continue;
      const n = Number(rec.n) || 0, last = Number(rec.last) || 0;
      stmts.push(env.DB.prepare(
        `INSERT INTO progress (user, qid, rec, n, last) VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT(user, qid) DO UPDATE SET rec = excluded.rec, n = excluded.n, last = excluded.last
         WHERE excluded.n > progress.n OR (excluded.n = progress.n AND excluded.last > progress.last)`,
      ).bind(user, qid, JSON.stringify(rec), n, last));
    }
    for (let i = 0; i < stmts.length; i += 100) await env.DB.batch(stmts.slice(i, i + 100));
    return json({ ok: true, n: stmts.length });
  }

  // ------------------------------------------------ 修正版
  if (p === "/overrides" && M === "GET") {
    const { results } = await env.DB.prepare("SELECT qid, data, kind, raw_hash, by, at FROM overrides").all();
    return json({ overrides: results.map((r) => ({ ...r, data: JSON.parse(r.data) })) });
  }
  if (p === "/override" && M === "POST") {
    const ps = body.data?.parts; // 複数の問題への分割
    const err = Array.isArray(ps) ? (ps.length < 2 || ps.length > 40 ? "分割は 2〜40 問にしてください" : ps.map((x, i) => { const e = checkQuestion(x); return e ? `${i + 1} 問目: ${e}` : ""; }).find(Boolean)) : checkQuestion(body.data);
    if (err) throw fail(400, err);
    await putOverride(env, body.qid, body.data, "manual", body.raw_hash, user);
    return json({ ok: true });
  }
  if (p === "/override" && M === "DELETE") {
    await env.DB.prepare("DELETE FROM overrides WHERE qid = ?").bind(url.searchParams.get("qid")).run();
    return json({ ok: true });
  }

  // ------------------------------------------------ 不備報告（＋AIでその場で修正）
  if (p === "/report" && M === "POST") {
    await bump(env, user, "report", 100);
    const q = body.question || {};
    const mode = body.mode === "content" ? "content" : "format", target = FORMATS[body.target] ? body.target : "auto";
    const comment = reportTag(mode, target) + String(body.comment || "").slice(0, 1000);
    await env.DB.prepare("INSERT INTO reports (qid, subject, label, comment, raw_hash, by, at) VALUES (?,?,?,?,?,?,?)")
      .bind(body.qid, body.subject || "", q.label || "", comment, body.raw_hash || "", user, now()).run();
    if (!body.ai) return json({ ok: true });
    const fixed = await aiFix(env, q, body.raw || {}, comment);
    if (!fixed.ok) return json({ ok: true, fixed: null, reason: fixed.reason });
    fixed.data.images = Array.isArray(q.images) ? q.images : undefined; // 追加した図は残す
    await putOverride(env, body.qid, fixed.data, "ai", body.raw_hash, user);
    return json({ ok: true, fixed: fixed.data, note: fixed.data._note || "" });
  }
  // 問題に図を足す（画像を置いて ID を返す。問題への反映は /override で images を送る）
  if (p === "/qimg" && M === "POST") {
    await bump(env, user, "qimg", 60);
    const type = (req.headers.get("content-type") || "").split(";")[0];
    if (!/^image\/(png|jpeg|webp|gif)$/.test(type)) throw fail(400, "png / jpeg / webp / gif の画像を送ってください");
    const buf = await req.arrayBuffer();
    if (buf.byteLength > 8 * 1048576) throw fail(413, "画像は 8MB までです");
    const id = (await sha256hex(buf)).slice(0, 20);
    const inKv = await putBlob(env, "img:" + id, buf, { type });
    if (inKv) { // 一覧への登録に失敗しても画像は使える（次の publish で整う）
      try {
        const ids = new Set(JSON.parse((await kget(env, "cfg:imgs")) || "[]")); ids.add(id);
        await kput(env, "cfg:imgs", JSON.stringify([...ids]));
      } catch (e) {}
    }
    return json({ ok: true, id, temp: !inKv });
  }
  if (p === "/reports" && M === "GET") {
    const { results } = await env.DB.prepare("SELECT * FROM reports ORDER BY at DESC LIMIT 300").all();
    return json({ reports: results });
  }

  // ------------------------------------------------ AI補足
  if (p === "/supplements" && M === "GET") {
    const { results } = await env.DB.prepare("SELECT * FROM supplements WHERE merged = 0 ORDER BY at").all();
    return json({ supplements: results });
  }
  if (p === "/supplement" && M === "POST") {
    if (!body.body || !body.subject) throw fail(400, "内容が空です");
    const r = await env.DB.prepare("INSERT INTO supplements (subject, qid, unit, title, body, by, at) VALUES (?,?,?,?,?,?,?)")
      .bind(body.subject, body.qid || null, body.unit || "", (body.title || "").slice(0, 300), body.body.slice(0, 20000), user, now()).run();
    return json({ ok: true, id: r.meta.last_row_id });
  }
  if (p === "/supplement" && M === "DELETE") {
    await env.DB.prepare("DELETE FROM supplements WHERE id = ?").bind(Number(url.searchParams.get("id"))).run();
    return json({ ok: true });
  }

  // ------------------------------------------------ 問題の画像（publish 時に取り込んだもの）
  if (p.startsWith("/img/") && M === "GET") {
    const id = p.slice(5);
    if (!/^[0-9a-f]{8,40}$/.test(id)) throw fail(400, "不正な ID");
    const r = await env.KV.getWithMetadata("img:" + id, { type: "stream" });
    if (!r.value) {
      const t = await getTmpBlob(env, "img:" + id);
      if (t) return new Response(t.buf, { headers: { "content-type": t.meta?.type || "image/jpeg", "cache-control": "private, max-age=60" } });
      throw fail(404, "画像が見つかりません");
    }
    return new Response(r.value, { headers: { "content-type": r.metadata?.type || "image/jpeg", "cache-control": "private, max-age=2592000, immutable" } });
  }

  // ------------------------------------------------ スプレッドシート監視（設定できるのはノートの持ち主だけ）
  if (p === "/watch") {
    const owner = (await kget(env, "cfg:owner")) || "";
    const can = !!owner && user === owner;
    if (M === "GET") {
      if (!can) return json({ can: false });
      const cfg = JSON.parse((await kget(env, "cfg:watch")) || "{}");
      const rep = JSON.parse((await kget(env, "cfg:watch_found")) || "{}");
      return json({ can: true, cfg, found: rep.found || {}, status: rep.status || [], at: rep.at || 0 });
    }
    if (M === "PUT") {
      if (!can) throw fail(403, "設定できるのはノートの持ち主だけです");
      const sheets = (Array.isArray(body.sheets) ? body.sheets : []).slice(0, 10).map((x) => ({
        url: String(x.url || "").trim().slice(0, 300), name: String(x.name || "").trim().slice(0, 40), by: String(x.by || "").trim().slice(0, 40) })).filter((x) => x.url);
      for (const x of sheets) if (!/^https:\/\/docs\.google\.com\/spreadsheets\/d\//.test(x.url)) throw fail(400, "Google スプレッドシートの URL を入れてください: " + x.url.slice(0, 60));
      const map = {};
      for (const [k, v] of Object.entries(body.map && typeof body.map === "object" ? body.map : {})) {
        const t = String(v || "").trim().slice(0, 60);
        if (t && !/[\/\\\u0000-\u001f]/.test(t)) map[String(k).slice(0, 120)] = t;
      }
      const ok = (x) => x && !/[\/\\\u0000-\u001f]/.test(x);
      const dflt = String(body.dflt || "").trim().slice(0, 60), dk = String(body.dflt_kokushi || "").trim().slice(0, 60);
      await kput(env, "cfg:watch", JSON.stringify({ sheets, map, dflt: ok(dflt) ? dflt : "CBT", dflt_kokushi: ok(dk) ? dk : "国試", at: now() }));
      return json({ ok: true });
    }
  }

  // ------------------------------------------------ データの追加（誰でも。publish 時に取り込まれる）
  if (p.startsWith("/contrib")) {
    await contribMigrate(env);
    const owner = (await kget(env, "cfg:owner")) || "";
    const row = async (id) => {
      const r = await env.DB.prepare("SELECT * FROM contribs WHERE id = ?").bind(id).first();
      if (!r) throw fail(404, "見つかりません");
      return r;
    };
    if (p === "/contrib" && M === "GET") {
      const { results } = await env.DB.prepare("SELECT * FROM contribs WHERE status != 'uploading' OR user = ? ORDER BY at DESC LIMIT 500").bind(user).all();
      return json({ items: results.map((r) => ({ ...r, files: JSON.parse(r.files || "[]"), mine: r.user === user, can: r.user === user || (owner && user === owner) })), owner });
    }
    if (p === "/contrib" && M === "POST") {
      const subject = String(body.subject || "").trim().slice(0, 60);
      const files = (Array.isArray(body.files) ? body.files : []).slice(0, 12).map((f) => ({ name: String(f.name || "").slice(0, 120), size: Number(f.size) || 0 }));
      if (!subject || /[\/\\\u0000-\u001f]/.test(subject)) throw fail(400, "分野（科目）名が不正です");
      if (!files.length) throw fail(400, "ファイルがありません");
      for (const f of files) {
        if (!/\.(xlsx|xlsm|csv|pdf|docx|pptx|png|jpe?g)$/i.test(f.name)) throw fail(400, `${f.name}: xlsx / csv / pdf / docx / pptx / 画像 だけ追加できます`);
        if (f.size > MAX_FILE) throw fail(400, `${f.name}: ${MAX_FILE / 1048576}MB までです`);
      }
      const recent = await env.DB.prepare("SELECT COUNT(*) AS n FROM contribs WHERE user = ? AND at > ?").bind(user, now() - 864e5).first();
      if (recent.n >= 20) throw fail(429, "1日に追加できるのは20回までです");
      const id = [...crypto.getRandomValues(new Uint8Array(6))].map((x) => x.toString(16).padStart(2, "0")).join("");
      await env.DB.prepare("INSERT INTO contribs (id, user, subject, orig_subject, note, files, status, at, changed) VALUES (?,?,?,?,?,?, 'uploading', ?, ?)")
        .bind(id, user, subject, subject, String(body.note || "").slice(0, 500), JSON.stringify(files), now(), now()).run();
      return json({ ok: true, id });
    }
    const m = p.match(/^\/contrib\/([0-9a-f]{12})(?:\/(\w+))?(?:\/(\d+))?$/);
    if (!m) throw fail(404, "not found");
    const c = await row(m[1]);
    const files = JSON.parse(c.files || "[]");
    if (rawUpload) {
      const n = Number(m[2]);
      if (c.user !== user || c.status !== "uploading") throw fail(403, "このデータには追加できません");
      if (!files[n]) throw fail(400, "ファイル番号が不正です");
      // 大きなファイルは 20MB ずつ分けて送られてくる（KV の1値は 25MiB まで）。?parts=K の最後の分が届いたら完了
      const k = m[3] === undefined ? 0 : Number(m[3]), parts = Math.max(1, Math.min(16, Number(url.searchParams.get("parts")) || 1));
      const buf = await req.arrayBuffer();
      if (buf.byteLength > CHUNK) throw fail(413, "1回に送れるのは 20MB までです");
      await putBlob(env, parts > 1 ? `contrib:${c.id}:${n}:${k}` : `contrib:${c.id}:${n}`, buf);
      files[n].parts = parts;
      files[n].got = (files[n].got || 0) + buf.byteLength;
      if (k === parts - 1) { files[n].ok = true; files[n].size = files[n].got; delete files[n].got; }
      await env.DB.prepare("UPDATE contribs SET files = ? WHERE id = ?").bind(JSON.stringify(files), c.id).run();
      return json({ ok: true });
    }
    if (m[2] === "submit" && M === "POST") {
      if (c.user !== user || c.status !== "uploading") throw fail(403, "送信済みです");
      if (!files.every((f) => f.ok)) throw fail(400, "送信できていないファイルがあります");
      await env.DB.prepare("UPDATE contribs SET status = 'pending', changed = ? WHERE id = ?").bind(now(), c.id).run();
      return json({ ok: true });
    }
    if (m[2] === "action" && M === "POST") {
      if (!(c.user === user || (owner && user === owner))) throw fail(403, "追加した本人（またはノートの持ち主）だけが操作できます");
      const a = body.action;
      if (a === "cancel") { // 送信途中・未反映のものを取り消す
        if (!["uploading", "pending", "failed"].includes(c.status)) throw fail(400, "反映済みのものは「取り除く」を使ってください");
        for (let i = 0; i < files.length; i++) for (const key of blobKeys(c.id, i, files[i])) await kdel(env, key);
        await env.DB.prepare("DELETE FROM contribs WHERE id = ?").bind(c.id).run();
      } else if (a === "remove") {
        await env.DB.prepare("UPDATE contribs SET status = 'removed', changed = ? WHERE id = ?").bind(now(), c.id).run();
      } else if (a === "retry") { // 取り込めなかったものを、次のデータ更新でもう一度読む
        if (c.status !== "failed") throw fail(400, "取り込めなかったデータだけ再取り込みできます");
        if (files.some((f) => f.purged)) throw fail(400, "元ファイルがサイト側に残っていないため再取り込みできません（もう一度追加してください）");
        await env.DB.prepare("UPDATE contribs SET status = 'pending', msg = '', changed = ? WHERE id = ?").bind(now(), c.id).run();
      } else if (a === "restore") {
        await env.DB.prepare("UPDATE contribs SET status = 'pending', changed = ? WHERE id = ?").bind(now(), c.id).run();
      } else if (a === "move") {
        const to = String(body.subject || "").trim().slice(0, 60);
        if (!to || /[\/\\\u0000-\u001f]/.test(to)) throw fail(400, "移動先の分野名が不正です");
        await env.DB.prepare("UPDATE contribs SET subject = ?, status = CASE WHEN status = 'removed' THEN 'removed' ELSE 'pending' END, changed = ? WHERE id = ?").bind(to, now(), c.id).run();
      } else throw fail(400, "不明な操作です");
      return json({ ok: true });
    }
    throw fail(404, "not found");
  }

  // ------------------------------------------------ 全科目のスライド・資料から文字検索
  // メモに付けるリンクの情報（タイトル・サムネイル画像）。ブラウザからは他のサイトを直接読めないので Worker が代わりに読む
  if (p === "/linkinfo" && M === "GET") return json(await linkInfo(String(url.searchParams.get("url") || "")));
  if (p === "/slidesearch" && M === "GET") {
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    if (q.length < 2) return json({ hits: [] });
    const words = q.split(/\s+/).filter(Boolean).slice(0, 5), hits = [];
    // D1 に置いた文字から探す。1行＝1つの資料の最大40ページ分（行数を減らして、D1 の読み書きの無料枠を節約）
    try {
      const esc_ = (w) => "%" + w.replace(/[\\%_]/g, (c) => "\\" + c) + "%";
      const { results } = await env.DB.prepare(`SELECT subject, f, p, t FROM stext_chunks WHERE ${words.map((_, i) => `lower(t) LIKE ?${i + 1} ESCAPE '\\'`).join(" AND ")} LIMIT 300`)
        .bind(...words.map(esc_)).all();
      const n = results.length || (await env.DB.prepare("SELECT 1 FROM stext_chunks LIMIT 1").first());
      if (n) {
        for (const r of results) { // 当たった資料の中で、ページごとに探す
          r.t.split("\f").forEach((pg, k) => {
            if (hits.length >= 200) return;
            const t = pg.toLowerCase();
            if (!words.every((w) => t.includes(w))) return;
            const i = t.indexOf(words[0]);
            hits.push({ subject: r.subject, f: r.f, p: r.p + k, s: pg.slice(Math.max(0, i - 30), i + 60) });
          });
          if (hits.length >= 200) break;
        }
        return json({ hits });
      }
    } catch (e) { /* まだ D1 に移していない（古い publish）→ 従来の方法 */ }
    for (const subj of JSON.parse((await kget(env, "cfg:stext_list")) || "[]")) {
      const rows = JSON.parse((await kget(env, "stext:" + subj)) || "[]");
      for (const r of rows) {
        const t = r.t.toLowerCase();
        if (!words.every((w) => t.includes(w))) continue;
        const i = t.indexOf(words[0]);
        hits.push({ subject: subj, f: r.f, p: r.p, s: r.t.slice(Math.max(0, i - 30), i + 60) });
        if (hits.length >= 200) break;
      }
      if (hits.length >= 200) break;
    }
    return json({ hits });
  }
  // ------------------------------------------------ オリジナル問題の自動生成の設定（見るのは誰でも、変えるのはノートの持ち主だけ）
  if (p === "/qgen" && M === "GET") {
    return json({ cfg: JSON.parse((await kget(env, "cfg:qgen")) || "{}"), materials: JSON.parse((await kget(env, "cfg:materials")) || "[]") });
  }
  if (p === "/qgen" && M === "PUT") {
    const owner = (await kget(env, "cfg:owner")) || "";
    if (!owner || user !== owner) throw fail(403, "ノートの持ち主だけが変更できます");
    const n = {};
    for (const [k, v] of Object.entries(body.n || {})) { const x = Math.max(0, Math.min(50, Number(v) || 0)); if (x) n[String(k).slice(0, 60)] = x; }
    const prio = (Array.isArray(body.prio) ? body.prio : []).map((x) => String(x).slice(0, 40)).slice(0, 500);
    await kput(env, "cfg:qgen", JSON.stringify({ n, default: Math.max(0, Math.min(50, Number(body.default) || 0)), prio, at: now() }));
    return json({ ok: true });
  }
  // ------------------------------------------------ 読めなかった資料と「取り直す」指定（ノートの持ち主だけ）
  if (p === "/slideproblems" && M === "GET") {
    return json({ items: JSON.parse((await kget(env, "cfg:slide_problems")) || "[]"), refetch: JSON.parse((await kget(env, "cfg:refetch")) || "[]") });
  }
  if (p === "/refetch" && M === "PUT") {
    const owner = (await kget(env, "cfg:owner")) || "";
    if (!owner || user !== owner) throw fail(403, "ノートの持ち主だけが操作できます");
    const pat = String(body.pat || "").trim().slice(0, 200);
    let l = JSON.parse((await kget(env, "cfg:refetch")) || "[]");
    if (body.remove) l = l.filter((x) => x.pat !== pat);
    else if (pat && !l.some((x) => x.pat === pat)) l.push({ pat, by: user, at: now() });
    await kput(env, "cfg:refetch", JSON.stringify(l.slice(-50)));
    return json({ ok: true, refetch: l });
  }

  // ------------------------------------------------ 講義スライド（PDF）
  if (p.startsWith("/slide/") && M === "GET") {
    const id = p.slice(7);
    if (!/^[0-9a-f]{8,40}$/.test(id)) throw fail(400, "不正な ID");
    const H = { "content-type": "application/pdf", "cache-control": "private, max-age=2592000, immutable" };
    if (env.R2) { // 大きな資料は R2 に置いてある（あれば優先）
      const o = await env.R2.get("pdf/" + id);
      if (o) return new Response(o.body, { headers: { ...H, "content-length": String(o.size) } });
    }
    const tk = await tmpKeySet(env);
    if (tk.has("pdf:" + id)) { const t = await getTmpBlob(env, "pdf:" + id); if (t) return new Response(t.buf, { headers: H }); }
    const body = tk.has("pdfn:" + id) ? null : await env.KV.get("pdf:" + id, { type: "stream" });
    if (body) return new Response(body, { headers: H });
    // 24MB を超える PDF は 20MB ずつに分けて置いてある → 順につないで返す（一度に持つのは1つ分だけ）
    const meta = JSON.parse((await kget(env, "pdfn:" + id)) || "null");
    if (!meta) throw fail(404, "スライドが見つかりません（publish し直してください）");
    let k = 0;
    const stream = new ReadableStream({
      async pull(ctl) {
        if (k >= meta.n) { ctl.close(); return; }
        const b = await kgetBuf(env, `pdf:${id}:${k++}`);
        if (!b) { ctl.error(new Error("スライドの一部が見つかりません")); return; }
        ctl.enqueue(new Uint8Array(b));
      },
    });
    return new Response(stream, { headers: { ...H, ...(meta.size ? { "content-length": String(meta.size) } : {}) } });
  }
  // ------------------------------------------------ 資料群（スライド参照・家のサーバーの資料など）の一覧と、科目の割当（publish なしで反映）
  if (p === "/resfiles" && M === "GET") {
    return json({ cat: JSON.parse((await kget(env, "cfg:resfiles")) || "null"), assign: JSON.parse((await kget(env, "cfg:resassign")) || "{}"),
      owner: (await kget(env, "cfg:owner")) || "" });
  }
  if (p === "/aicfg" && M === "GET") {
    const sel = (await kget(env, "cfg:ai")) || env.AI_PROVIDER || "groq";
    return json({ sel, avail: Object.keys(AI_NAMES).filter((n) => aiProv(env, n)), owner: (await kget(env, "cfg:owner")) || "" });
  }
  if (p === "/aicfg" && M === "PUT") {
    const owner = (await kget(env, "cfg:owner")) || "";
    if (owner && user !== owner) throw fail(403, "AI の切り替えはノートの持ち主だけができます");
    if (!AI_NAMES[body.sel]) throw fail(400, "不正な指定です");
    await kput(env, "cfg:ai", body.sel);
    return json({ ok: true });
  }
  if (p === "/resassign" && M === "PUT") { // {key: "資料群:パス" または "資料群:フォルダ/", subject: 科目名 | "-"（使わない） | ""（自動に戻す）}
    const owner = (await kget(env, "cfg:owner")) || "";
    if (owner && user !== owner) throw fail(403, "資料の割当はノートの持ち主だけが変更できます");
    const items = Array.isArray(body.items) ? body.items : [{ key: body.key, subject: body.subject }];
    const a = JSON.parse((await kget(env, "cfg:resassign")) || "{}");
    for (const it of items.slice(0, 500)) {
      const k = String(it.key || "").slice(0, 400), v = String(it.subject ?? "").slice(0, 60);
      if (!/^[\w]+:/.test(k)) throw fail(400, "不正な指定です");
      if (v) a[k] = v; else delete a[k];
    }
    await kput(env, "cfg:resassign", JSON.stringify(a));
    return json({ ok: true, assign: a });
  }
  // 資料群ごとの「この問題の関連ページ」（スライド参照は /slidepin）
  if (p === "/respins" && M === "GET") {
    await extraMigrate(env);
    const { results } = await env.DB.prepare("SELECT qid, g, file, page, by, at FROM res_pins").all();
    return json({ pins: results });
  }
  if (p === "/respin" && M === "POST") {
    await extraMigrate(env);
    const qid = String(body.qid || ""), g = String(body.g || "").slice(0, 20);
    if (!qid || !/^\w+$/.test(g)) throw fail(400, "qid / 資料群がありません");
    if (!body.file) await env.DB.prepare("DELETE FROM res_pins WHERE qid = ? AND g = ?").bind(qid, g).run();
    else await env.DB.prepare(
      "INSERT INTO res_pins (qid, g, file, page, by, at) VALUES (?1,?2,?3,?4,?5,?6) ON CONFLICT(qid, g) DO UPDATE SET file=?3, page=?4, by=?5, at=?6",
    ).bind(qid, g, String(body.file).slice(0, 40), Math.max(1, Number(body.page) || 1), user, now()).run();
    return json({ ok: true });
  }
  // ------------------------------------------------ 問題を他の科目にも登録（全員で共有）
  if (p === "/qlinks" && M === "GET") {
    await env.DB.prepare("CREATE TABLE IF NOT EXISTS q_links (qid TEXT NOT NULL, subject TEXT NOT NULL, by TEXT, at INTEGER, PRIMARY KEY (qid, subject))").run();
    const { results } = await env.DB.prepare("SELECT qid, subject, by, at FROM q_links").all();
    return json({ links: results });
  }
  if (p === "/qlink" && M === "POST") {
    const qid = String(body.qid || ""), subj = String(body.subject || "").slice(0, 80);
    if (!qid || !subj) throw fail(400, "qid・subject がありません");
    await env.DB.prepare("CREATE TABLE IF NOT EXISTS q_links (qid TEXT NOT NULL, subject TEXT NOT NULL, by TEXT, at INTEGER, PRIMARY KEY (qid, subject))").run();
    if (body.on) await env.DB.prepare("INSERT OR REPLACE INTO q_links (qid, subject, by, at) VALUES (?,?,?,?)").bind(qid, subj, user, now()).run();
    else await env.DB.prepare("DELETE FROM q_links WHERE qid = ? AND subject = ?").bind(qid, subj).run();
    return json({ ok: true });
  }
  // ------------------------------------------------ 資料の表示名の変更（ファイル ID で区別。中身・ID は変えない）
  if (p === "/fnames" && M === "GET") {
    await env.DB.prepare("CREATE TABLE IF NOT EXISTS file_names (fid TEXT PRIMARY KEY, name TEXT NOT NULL, orig TEXT, by TEXT, at INTEGER)").run();
    const { results } = await env.DB.prepare("SELECT fid, name, orig, by, at FROM file_names").all();
    return json({ names: results });
  }
  if (p === "/fname" && M === "POST") {
    const fid = String(body.fid || "").slice(0, 40), name = String(body.name || "").trim().slice(0, 120);
    if (!/^[0-9a-zA-Z_-]{6,40}$/.test(fid)) throw fail(400, "ファイル ID が不正です");
    await env.DB.prepare("CREATE TABLE IF NOT EXISTS file_names (fid TEXT PRIMARY KEY, name TEXT NOT NULL, orig TEXT, by TEXT, at INTEGER)").run();
    if (!name) await env.DB.prepare("DELETE FROM file_names WHERE fid = ?").bind(fid).run();
    else await env.DB.prepare("INSERT OR REPLACE INTO file_names (fid, name, orig, by, at) VALUES (?,?,?,?,?)").bind(fid, name, String(body.orig || "").slice(0, 300), user, now()).run();
    return json({ ok: true });
  }
  if (p === "/slidepins" && M === "GET") {
    const { results } = await env.DB.prepare("SELECT qid, file, page, by, at FROM slide_pins").all();
    return json({ pins: results });
  }
  if (p === "/slidepin" && M === "POST") {
    const qid = String(body.qid || "");
    if (!qid) throw fail(400, "qid がありません");
    if (!body.file) await env.DB.prepare("DELETE FROM slide_pins WHERE qid = ?").bind(qid).run();
    else await env.DB.prepare(
      "INSERT INTO slide_pins (qid, file, page, by, at) VALUES (?1,?2,?3,?4,?5) ON CONFLICT(qid) DO UPDATE SET file=?2, page=?3, by=?4, at=?5",
    ).bind(qid, String(body.file).slice(0, 40), Math.max(1, Number(body.page) || 1), user, now()).run();
    return json({ ok: true });
  }

  // ------------------------------------------------ メモ（投稿形式。1問に何件でも・タイトルつき・既定で全員に共有（匿名））
  // ------------------------------------------------ スライドに直接付けるメモ（ページ上の範囲 x,y,w,h は 0〜1 の割合）
  // ------------------------------------------------ 単語帳（全員共通。PIN のある人なら誰でも足す・直す・消すことができる）
  if (p === "/gloss" && M === "GET") {
    await ensureGloss(env);
    const { results } = await env.DB.prepare("SELECT * FROM gloss LIMIT 20000").all();
    return json({ items: results.map(glossRow) });
  }
  if (p === "/gloss" && M === "PUT") {
    await ensureGloss(env);
    const id = String(body.id || "").slice(0, 60), term = String(body.term || "").trim().slice(0, 120);
    if (!/^[gu]:[\w-]{3,}$/.test(id)) throw fail(400, "id が不正です");
    if (!term) throw fail(400, "見出し語がありません");
    await env.DB.prepare(`INSERT INTO gloss (id, term, aliases, kind, tags, short, body, refs, src, h, deleted, by, updated, en) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,'user','',0,?9,?10,?11)
      ON CONFLICT(id) DO UPDATE SET term=?2, aliases=?3, kind=?4, tags=?5, short=?6, body=?7, refs=?8, src='user', deleted=0, by=?9, updated=?10, en=?11`)
      .bind(id, term, glossList(body.aliases, 30, 80), String(body.kind || "").slice(0, 20), glossList(body.tags, 10, 30), String(body.short || "").slice(0, 200), String(body.body || "").slice(0, 8000),
        JSON.stringify((Array.isArray(body.refs) ? body.refs : []).slice(0, 30)), user, now(), String(body.en || "").trim().slice(0, 200)).run();
    return json({ ok: true, id });
  }
  if (p === "/gloss" && M === "DELETE") { // 消した印を残す（publish で seed がまた入らないように）
    await ensureGloss(env);
    const id = String(url.searchParams.get("id") || "");
    await env.DB.prepare("UPDATE gloss SET deleted = 1, src = 'user', by = ?, updated = ? WHERE id = ?").bind(user, now(), id).run();
    return json({ ok: true });
  }
  if (p === "/slidenotes" && M === "GET") {
    await env.DB.prepare(SLIDE_NOTES_SQL).run();
    const fid = String(url.searchParams.get("fid") || "");
    const { results } = await env.DB.prepare(`SELECT id, fid, page, x, y, w, h, title, body, shared, user, at, updated, (user = ?1) AS mine FROM slide_notes WHERE (user = ?1 OR shared = 1)${fid ? " AND fid = ?2" : ""} ORDER BY page, y LIMIT 3000`)
      .bind(...(fid ? [user, fid] : [user])).all();
    return json({ notes: results.map((x) => ({ ...x, mine: !!x.mine, shared: !!x.shared, user: x.mine ? x.user : "" })) });
  }
  if (p === "/slidenote" && (M === "POST" || M === "PUT")) {
    await env.DB.prepare(SLIDE_NOTES_SQL).run();
    const n = (v) => Math.max(0, Math.min(1, Number(v) || 0));
    const title = String(body.title || "").slice(0, 200), text = String(body.body || "").slice(0, 20000), shared = body.shared === false ? 0 : 1;
    if (M === "POST") {
      const fid = String(body.fid || "").slice(0, 60);
      if (!fid) throw fail(400, "資料がありません");
      const r = await env.DB.prepare("INSERT INTO slide_notes (fid, page, x, y, w, h, title, body, shared, user, at, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
        .bind(fid, Math.max(1, Number(body.page) || 1), n(body.x), n(body.y), n(body.w), n(body.h), title, text, shared, user, now(), now()).run();
      return json({ ok: true, id: r.meta.last_row_id });
    }
    const id = Number(body.id), row = await env.DB.prepare("SELECT user FROM slide_notes WHERE id = ?").bind(id).first();
    if (!row) throw fail(404, "メモが見つかりません");
    if (row.user !== user) throw fail(403, "自分のメモだけ変えられます");
    await env.DB.prepare("UPDATE slide_notes SET title = ?, body = ?, shared = ?, updated = ? WHERE id = ?").bind(title, text, shared, now(), id).run();
    return json({ ok: true });
  }
  if (p === "/slidenote" && M === "DELETE") {
    const id = Number(url.searchParams.get("id")), row = await env.DB.prepare("SELECT user FROM slide_notes WHERE id = ?").bind(id).first();
    if (row && row.user !== user) throw fail(403, "自分のメモだけ消せます");
    await env.DB.prepare("DELETE FROM slide_notes WHERE id = ?").bind(id).run();
    return json({ ok: true });
  }
  if (p === "/memoposts" && M === "GET") {
    await extraMigrate(env);
    const { results } = await env.DB.prepare(
      "SELECT id, qid, subject, title, body, refs, shared, archived, at, updated, (user = ?1) AS mine FROM memo_posts WHERE user = ?1 OR shared = 1 ORDER BY at DESC LIMIT 5000",
    ).bind(user).all();
    return json({ posts: results.map((x) => ({ ...x, refs: safeJson(x.refs, []), mine: !!x.mine, shared: !!x.shared, archived: !!x.archived })) });
  }
  if (p === "/memopost" && (M === "POST" || M === "PUT")) {
    await extraMigrate(env);
    const refs = (r) => (Array.isArray(r) ? r : []).slice(0, 40).map((x) => ({
      t: ["slide", "qa", "memo", "sup", "file", "link"].includes(x.t) ? x.t : "slide",
      ...(x.t === "link" ? { url: /^https?:\/\//.test(x.url || "") ? String(x.url).slice(0, 1000) : "", thumb: /^https?:\/\//.test(x.thumb || "") ? String(x.thumb).slice(0, 1000) : "", site: String(x.site || "").slice(0, 100) } : {}),
      id: String(x.id ?? "").slice(0, 200), file: String(x.file || "").slice(0, 100), page: Number(x.page) || 1,
      subject: String(x.subject || "").slice(0, 100), title: String(x.title || "").slice(0, 200), type: String(x.type || "").slice(0, 80) }));
    if (M === "POST") {
      const qid = String(body.qid || "").slice(0, 200);
      if (!qid) throw fail(400, "qid がありません");
      const text = String(body.body || "").slice(0, 30000);
      if (!text.trim() && !(body.refs || []).length) throw fail(400, "メモが空です");
      const r = await env.DB.prepare("INSERT INTO memo_posts (user, qid, subject, title, body, refs, shared, archived, at, updated) VALUES (?,?,?,?,?,?,?,0,?,?) RETURNING id")
        .bind(user, qid, String(body.subject || "").slice(0, 100), String(body.title || "").trim().slice(0, 100), text, JSON.stringify(refs(body.refs)),
          body.shared === false ? 0 : 1, now(), now()).first();
      return json({ ok: true, id: r.id });
    }
    const id = Number(body.id), sets = [], vals = [];
    if (typeof body.title === "string") { sets.push("title = ?"); vals.push(body.title.trim().slice(0, 100)); }
    if (typeof body.body === "string") { sets.push("body = ?"); vals.push(body.body.slice(0, 30000)); }
    if (Array.isArray(body.refs)) { sets.push("refs = ?"); vals.push(JSON.stringify(refs(body.refs))); }
    if (typeof body.shared === "boolean") { sets.push("shared = ?"); vals.push(body.shared ? 1 : 0); }
    if (typeof body.archived === "boolean") { sets.push("archived = ?"); vals.push(body.archived ? 1 : 0); }
    if (!id || !sets.length) throw fail(400, "変更がありません");
    const r = await env.DB.prepare(`UPDATE memo_posts SET ${sets.join(", ")}, updated = ? WHERE id = ? AND user = ?`).bind(...vals, now(), id, user).run();
    if (!r.meta.changes) throw fail(403, "自分のメモだけ変更できます");
    return json({ ok: true });
  }
  if (p === "/memopost" && M === "DELETE") {
    await extraMigrate(env);
    const r = await env.DB.prepare("DELETE FROM memo_posts WHERE id = ? AND user = ?").bind(Number(url.searchParams.get("id")), user).run();
    if (!r.meta.changes) throw fail(403, "自分のメモだけ削除できます");
    return json({ ok: true });
  }
  // メモに付けるファイル（画像・PDF・Word など。1つ 20MB まで）
  if (p === "/memofile" && M === "PUT") {
    const buf = await req.arrayBuffer();
    if (buf.byteLength > CHUNK) throw fail(413, "20MB までです");
    const id = [...crypto.getRandomValues(new Uint8Array(10))].map((x) => x.toString(16).padStart(2, "0")).join("");
    const name = decodeURIComponent(req.headers.get("x-name") || "file").slice(0, 120), type = (req.headers.get("content-type") || "application/octet-stream").slice(0, 80);
    const inKv = await putBlob(env, "mfile:" + id, buf, { name, type, user });
    return json({ ok: true, id, name, type, temp: !inKv });
  }
  if (p.startsWith("/memofile/") && M === "GET") {
    const id = p.slice(10);
    if (!/^[0-9a-f]{20}$/.test(id)) throw fail(400, "不正な ID");
    const r = await env.KV.getWithMetadata("mfile:" + id, { type: "stream" });
    if (!r.value) {
      const t = await getTmpBlob(env, "mfile:" + id);
      if (t) return new Response(t.buf, { headers: { "content-type": t.meta?.type || "application/octet-stream", "cache-control": "private, max-age=60" } });
      throw fail(404, "ファイルがありません");
    }
    return new Response(r.value, { headers: { "content-type": r.metadata?.type || "application/octet-stream", "cache-control": "private, max-age=2592000, immutable" } });
  }

  // ------------------------------------------------ 回答後のメモ（旧形式。memo_posts に移行済み）
  if (p === "/memos" && M === "GET") {
    await extraMigrate(env);
    const { results } = await env.DB.prepare("SELECT qid, subject, body, refs, at FROM memos WHERE user = ? ORDER BY at DESC LIMIT 3000").bind(user).all();
    return json({ memos: results.map((x) => ({ ...x, refs: safeJson(x.refs, []) })) });
  }
  if (p === "/memo" && M === "PUT") {
    await extraMigrate(env);
    const qid = String(body.qid || "").slice(0, 200);
    if (!qid) throw fail(400, "qid がありません");
    const text = String(body.body || "").slice(0, 20000);
    const refs = (Array.isArray(body.refs) ? body.refs : []).slice(0, 40).map((r) => ({
      t: ["slide", "qa", "memo", "sup"].includes(r.t) ? r.t : "slide",
      id: String(r.id ?? "").slice(0, 200), file: String(r.file || "").slice(0, 100), page: Number(r.page) || 1,
      subject: String(r.subject || "").slice(0, 100), title: String(r.title || "").slice(0, 200) }));
    if (!text.trim() && !refs.length) await env.DB.prepare("DELETE FROM memos WHERE user = ? AND qid = ?").bind(user, qid).run();
    else await env.DB.prepare(
      "INSERT INTO memos (user, qid, subject, body, refs, at) VALUES (?1,?2,?3,?4,?5,?6) ON CONFLICT(user, qid) DO UPDATE SET subject=?3, body=?4, refs=?5, at=?6",
    ).bind(user, qid, String(body.subject || "").slice(0, 100), text, JSON.stringify(refs), now()).run();
    return json({ ok: true });
  }

  // ------------------------------------------------ 選択肢ごとの参考スライド（全員で共有。代表の1枚は /slidepin）
  if (p === "/optpins" && M === "GET") {
    await extraMigrate(env);
    const { results } = await env.DB.prepare("SELECT qid, opt, file, page, by FROM opt_pins").all();
    return json({ pins: results });
  }
  if (p === "/optpin" && M === "POST") {
    await extraMigrate(env);
    const qid = String(body.qid || "").slice(0, 200), opt = String(body.opt || "").slice(0, 20);
    if (!qid || !opt) throw fail(400, "qid / opt がありません");
    if (!body.file) await env.DB.prepare("DELETE FROM opt_pins WHERE qid = ? AND opt = ?").bind(qid, opt).run();
    else await env.DB.prepare(
      "INSERT INTO opt_pins (qid, opt, file, page, by, at) VALUES (?1,?2,?3,?4,?5,?6) ON CONFLICT(qid, opt) DO UPDATE SET file=?3, page=?4, by=?5, at=?6",
    ).bind(qid, opt, String(body.file).slice(0, 100), Math.max(1, Number(body.page) || 1), user, now()).run();
    return json({ ok: true });
  }

  // ------------------------------------------------ AIに質問の履歴（自分の分＋みんなの共有分。共有分は質問者を返さない）
  if (p === "/qa" && M === "GET") {
    await qaMigrate(env);
    const { results } = await env.DB.prepare(
      `SELECT id, subject, qid, label, unit, question, answer, at, shared, archived, title, (user = ?1) AS mine FROM qa_log
       WHERE user = ?1 OR shared = 1 ORDER BY at DESC LIMIT 3000`).bind(user).all();
    return json({ qa: results.map((x) => x.mine ? { ...x, mine: true, shared: !!x.shared, archived: !!x.archived }
      : { id: x.id, subject: x.subject, qid: x.qid, label: x.label, unit: x.unit, question: x.question, answer: x.answer, at: x.at, title: x.title || "", mine: false }) });
  }
  if (p === "/qa" && M === "POST") {
    await qaMigrate(env);
    const q = String(body.question || "").slice(0, 4000), a = String(body.answer || "").slice(0, 30000);
    if (!q || !a || !body.subject) throw fail(400, "内容がありません");
    const r = await env.DB.prepare(
      "INSERT INTO qa_log (user, subject, qid, label, unit, question, answer, at, shared, archived) VALUES (?,?,?,?,?,?,?,?,?,0) RETURNING id",
    ).bind(user, String(body.subject).slice(0, 100), body.qid ? String(body.qid).slice(0, 100) : null,
      String(body.label || "").slice(0, 200), String(body.unit || "").slice(0, 100), q, a, now(), body.shared === false ? 0 : 1).first();
    return json({ ok: true, id: r.id });
  }
  if (p === "/qa" && M === "PUT") { // 自分の質問だけ：共有する／共有解除、アーカイブ／戻す
    await qaMigrate(env);
    const id = Number(body.id), sets = [], vals = [];
    if (typeof body.shared === "boolean") { sets.push("shared = ?"); vals.push(body.shared ? 1 : 0); }
    if (typeof body.archived === "boolean") { sets.push("archived = ?"); vals.push(body.archived ? 1 : 0); }
    if (typeof body.title === "string") { sets.push("title = ?"); vals.push(body.title.trim().slice(0, 100)); }   // カードのタイトル（空にすると質問文の先頭に戻る）
    if (!id || !sets.length) throw fail(400, "変更内容がありません");
    const r = await env.DB.prepare(`UPDATE qa_log SET ${sets.join(", ")} WHERE id = ? AND user = ?`).bind(...vals, id, user).run();
    if (!r.meta.changes) throw fail(404, "自分の質問ではないか、見つかりません");
    return json({ ok: true });
  }
  if (p === "/qa" && M === "DELETE") {
    await env.DB.prepare("DELETE FROM qa_log WHERE id = ? AND user = ?").bind(Number(url.searchParams.get("id")), user).run();
    return json({ ok: true });
  }

  // ------------------------------------------------ AIに質問（ストリーミング）
  if (p === "/ask" && M === "POST") {
    await bump(env, user, "ask", Number(env.ASK_DAILY_LIMIT || 200));
    return ask(env, body);
  }
  throw fail(404, "not found");
}

let contribReady = false;
async function contribMigrate(env) { // 古いDBにもテーブルを作る（schema.sql を流す前に使われた場合の保険）
  if (contribReady) return;
  await env.DB.prepare(`CREATE TABLE IF NOT EXISTS contribs (id TEXT PRIMARY KEY, user TEXT NOT NULL, subject TEXT NOT NULL,
    orig_subject TEXT, note TEXT, files TEXT, status TEXT NOT NULL, n_q INTEGER DEFAULT 0, n_new INTEGER DEFAULT 0,
    n_merged INTEGER DEFAULT 0, msg TEXT, at INTEGER, built INTEGER, changed INTEGER)`).run();
  contribReady = true;
}
let qaReady = false;
const safeJson = (s, d) => { try { return JSON.parse(s) ?? d; } catch { return d; } };
let extraReady = false;
async function extraMigrate(env) { // 古いDBにも memos / opt_pins を作る（schema.sql を流す前に使われた場合の保険）
  if (extraReady) return;
  await env.DB.prepare("CREATE TABLE IF NOT EXISTS memos (user TEXT NOT NULL, qid TEXT NOT NULL, subject TEXT, body TEXT, refs TEXT, at INTEGER, PRIMARY KEY (user, qid))").run();
  await env.DB.prepare("CREATE TABLE IF NOT EXISTS opt_pins (qid TEXT NOT NULL, opt TEXT NOT NULL, file TEXT NOT NULL, page INTEGER NOT NULL, by TEXT, at INTEGER, PRIMARY KEY (qid, opt))").run();
  await env.DB.prepare("CREATE TABLE IF NOT EXISTS memo_posts (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT NOT NULL, qid TEXT NOT NULL, subject TEXT, title TEXT, body TEXT, refs TEXT, shared INTEGER NOT NULL DEFAULT 1, archived INTEGER NOT NULL DEFAULT 0, at INTEGER, updated INTEGER)").run();
  await env.DB.prepare("CREATE INDEX IF NOT EXISTS memo_posts_q ON memo_posts (qid)").run();
  await env.DB.prepare("CREATE TABLE IF NOT EXISTS res_pins (qid TEXT NOT NULL, g TEXT NOT NULL, file TEXT NOT NULL, page INTEGER NOT NULL, by TEXT, at INTEGER, PRIMARY KEY (qid, g))").run();
  if (!(await kget(env, "cfg:memo_migrated"))) { // 旧メモ（1問1件・自分だけ）を投稿形式へ。自分だけのまま移す
    await env.DB.prepare("INSERT INTO memo_posts (user, qid, subject, title, body, refs, shared, archived, at, updated) SELECT user, qid, subject, '', body, refs, 0, 0, at, at FROM memos").run();
    await kput(env, "cfg:memo_migrated", "1");
  }
  extraReady = true;
}
async function qaMigrate(env) { // 既存のDBに共有・アーカイブの列を足す（初回だけ。既にあればエラーを無視）
  if (qaReady) return;
  for (const c of ["shared INTEGER NOT NULL DEFAULT 1", "archived INTEGER NOT NULL DEFAULT 0", "title TEXT"])
    try { await env.DB.prepare("ALTER TABLE qa_log ADD COLUMN " + c).run(); } catch (e) {}
  try { await env.DB.prepare("CREATE INDEX IF NOT EXISTS qa_log_shared ON qa_log (shared, subject, at)").run(); } catch (e) {}
  qaReady = true;
}
// ---- KV の書き込み上限（1日1000回）に当たったとき、画像・メモの添付を D1 に一時退避する。次の publish で KV へ移す
const TMP_CH = 1000000;
async function tmpInit(env) {
  await env.DB.prepare("CREATE TABLE IF NOT EXISTS tmp_blobs (key TEXT NOT NULL, part INTEGER NOT NULL, meta TEXT, data BLOB, at INTEGER, PRIMARY KEY (key, part))").run();
}
let _tmpKeys = null, _tmpAt = 0;
async function tmpKeySet(env) { // 一時保存中のキー（10秒だけ覚える）
  if (_tmpKeys && Date.now() - _tmpAt < 10000) return _tmpKeys;
  try { const { results } = await env.DB.prepare("SELECT DISTINCT key FROM tmp_blobs").all(); _tmpKeys = new Set(results.map((r) => r.key)); } catch (e) { _tmpKeys = new Set(); }
  _tmpAt = Date.now(); return _tmpKeys;
}
async function kget(env, key) { // 文字の値。一時保存中のほうが新しいのでそちらを優先
  if ((await tmpKeySet(env)).has(key)) { const t = await getTmpBlob(env, key); if (t) return new TextDecoder().decode(t.buf); }
  return env.KV.get(key);
}
async function kgetBuf(env, key) { // バイナリ（ArrayBuffer か null）
  if ((await tmpKeySet(env)).has(key)) { const t = await getTmpBlob(env, key); if (t) return t.buf.buffer; }
  return env.KV.get(key, { type: "arrayBuffer" });
}
async function kdel(env, key) {
  await env.KV.delete(key).catch(() => {});
  if ((await tmpKeySet(env)).has(key)) { await env.DB.prepare("DELETE FROM tmp_blobs WHERE key = ?").bind(key).run(); _tmpKeys.delete(key); }
}
const kput = (env, key, text) => putBlob(env, key, new TextEncoder().encode(String(text)).buffer);
async function putBlob(env, key, buf, meta) { // KV に置く。上限などで失敗したら D1 に一時保存して false を返す
  try {
    await env.KV.put(key, buf, meta ? { metadata: meta } : undefined);
    if ((await tmpKeySet(env)).has(key)) { await env.DB.prepare("DELETE FROM tmp_blobs WHERE key = ?").bind(key).run(); _tmpKeys.delete(key); }
    return true;
  } catch (e) {
    await tmpInit(env);
    const used = (await env.DB.prepare("SELECT COALESCE(SUM(LENGTH(data)),0) AS n FROM tmp_blobs").first())?.n || 0;
    if (used + buf.byteLength > 400 * 1048576) throw fail(507, "KV の書き込み上限で、一時保存の枠（400MB）も使い切りました（limit exceeded）。KV の上限が戻ったあとに publish してください");
    const n = Math.max(1, Math.ceil(buf.byteLength / TMP_CH));
    for (let i = 0; i < n; i++) {
      await env.DB.prepare("INSERT OR REPLACE INTO tmp_blobs (key, part, meta, data, at) VALUES (?,?,?,?,?)")
        .bind(key, i, JSON.stringify({ n, meta: meta || null }), [...new Uint8Array(buf.slice(i * TMP_CH, (i + 1) * TMP_CH))], now()).run();
    }
    (await tmpKeySet(env)).add(key);
    return false;
  }
}
async function getTmpBlob(env, key) { // → { buf, meta } か null
  try {
    const { results } = await env.DB.prepare("SELECT part, meta, data FROM tmp_blobs WHERE key = ? ORDER BY part").bind(key).all();
    if (!results.length) return null;
    const parts = results.map((r) => new Uint8Array(r.data)), out = new Uint8Array(parts.reduce((a, b) => a + b.length, 0));
    let o = 0; for (const x of parts) { out.set(x, o); o += x.length; }
    return { buf: out, meta: safeJson(results[0].meta, {}).meta };
  } catch (e) { return null; }
}
async function flushBlobs(env) { // 一時退避したものを KV へ。KV が上限なら途中で止める
  await tmpInit(env);
  const { results } = await env.DB.prepare("SELECT DISTINCT key FROM tmp_blobs").all();
  let moved = 0, left = 0; const imgs = [], pdfs = [], stx = [];
  for (const { key } of results) {
    const b = await getTmpBlob(env, key);
    if (!b) continue;
    try { await env.KV.put(key, b.buf, b.meta ? { metadata: b.meta } : undefined); } catch (e) { left = results.length - moved; break; }
    await env.DB.prepare("DELETE FROM tmp_blobs WHERE key = ?").bind(key).run();
    if (key.startsWith("img:")) imgs.push(key.slice(4));
    else if (/^pdfn?:[0-9a-f]{8,40}$/.test(key)) pdfs.push(key.replace(/^pdfn?:/, ""));
    else if (key.startsWith("stext:")) stx.push(key.slice(6));
    moved++;
  }
  if (imgs.length && !left) {
    try { const all = new Set(JSON.parse((await kget(env, "cfg:imgs")) || "[]")); imgs.forEach((x) => all.add(x)); await kput(env, "cfg:imgs", JSON.stringify([...all])); } catch (e) {}
  }
  const addList = async (k, l) => { if (!l.length) return; try { const all = new Set(JSON.parse((await env.KV.get(k)) || "[]")); l.forEach((x) => all.add(x)); await env.KV.put(k, JSON.stringify([...all])); } catch (e) {} };
  await addList("cfg:pdfs", pdfs); await addList("cfg:stext_list", stx);
  _tmpKeys = null;
  return { moved, left };
}

async function bump(env, user, kind, limit) {
  const day = today() + ":" + kind;
  const r = await env.DB.prepare(
    "INSERT INTO ask_count (user, day, n) VALUES (?, ?, 1) ON CONFLICT(user, day) DO UPDATE SET n = n + 1 RETURNING n",
  ).bind(user, day).first();
  if (r && r.n > limit) throw fail(429, `今日の上限（${limit}回）に達しました`);
}

async function putOverride(env, qid, data, kind, rawHash, user) {
  if (!qid) throw fail(400, "qid がありません");
  await env.DB.prepare(
    `INSERT INTO overrides (qid, data, kind, raw_hash, by, at) VALUES (?,?,?,?,?,?)
     ON CONFLICT(qid) DO UPDATE SET data = excluded.data, kind = excluded.kind, raw_hash = excluded.raw_hash, by = excluded.by, at = excluded.at`,
  ).bind(qid, JSON.stringify(data), kind, rawHash || "", user, now()).run();
}

function checkImages(d) {
  if (d.images === undefined) return null;
  if (!Array.isArray(d.images) || d.images.length > 30) return "図の指定が不正です";
  for (const i of d.images) if (!i || !/^[0-9a-f]{8,40}$/.test(String(i.id))) return "図の ID が不正です";
  d.images = d.images.map((i) => ({ id: String(i.id), w: Number(i.w) || 0, h: Number(i.h) || 0, cap: String(i.cap || "").slice(0, 200) }));
  return null;
}

function checkQuestion(d) {
  if (!d || typeof d !== "object") return "データがありません";
  const ie = checkImages(d);
  if (ie) return ie;
  if (Object.keys(d).every((k) => k === "images" || k.startsWith("_"))) return d.images ? null : "データがありません"; // 図だけの修正
  if (!d.stem || String(d.stem).length < 2) return "問題文が空です";
  if (d.kind === "written") return null;
  const opts = d.options || [];
  if (opts.length < 2) return "選択肢が2つ未満です";
  const ids = opts.map((o) => String(o.id));
  if (new Set(ids).size !== ids.length) return "選択肢の記号が重複しています";
  if (opts.some((o) => !String(o.text || "").trim())) return "空の選択肢があります";
  const ans = (d.answer || []).map(String);
  if (!ans.length || !ans.every((a) => ids.includes(a))) return "正解が選択肢にありません";
  return null;
}

// ====================================================================== AI（Groq ／ Shaar ／ DeepSeek。使えないときは自動で次へ）
const AI_NAMES = { groq: "Groq", shaar: "Shaar", deepseek: "DeepSeek" };
function aiProv(env, name) {
  if (name === "groq") return env.GROQ_API_KEY && { url: env.GROQ_API_URL || "https://api.groq.com/openai/v1/chat/completions", key: env.GROQ_API_KEY, model: env.GROQ_MODEL || "openai/gpt-oss-120b" };
  if (name === "deepseek") return env.DEEPSEEK_API_KEY && { url: env.DEEPSEEK_API_URL || "https://api.deepseek.com/chat/completions", key: env.DEEPSEEK_API_KEY, model: env.DEEPSEEK_MODEL || "deepseek-v4-flash" };
  // Shaar（家のローカル LLM）は Tailscale の中だけなので、Cloudflare からは通常届かない。外から届くアドレス（Tailscale Funnel など）を SHAAR_URL にしたときだけ使う
  if (name === "shaar") return env.SHAAR_URL && env.SHAAR_KEY && { url: env.SHAAR_URL.replace(/\/$/, "") + "/chat/completions", key: env.SHAAR_KEY, model: "shaar-thread", noSystem: true };
  return null;
}
async function aiOrder(env) {
  const sel = (await kget(env, "cfg:ai")) || env.AI_PROVIDER || "groq";
  return [...new Set([sel, "shaar", "groq", "deepseek"])].filter((n) => aiProv(env, n));
}
async function deepseek(env, messages, { stream = false, json: asJson = false, max_tokens = 2000 } = {}) {
  const order = await aiOrder(env), errs = [];
  if (!order.length) throw fail(503, "AI の API キーが設定されていません（GROQ_API_KEY か DEEPSEEK_API_KEY）");
  for (const name of order) {
    const pv = aiProv(env, name);
    let msgs = typeof messages === "function" ? messages(name) : messages; // 関数なら AI ごとに作る（資料の量を AI の上限に合わせる）
    if (pv.noSystem) { // Shaar は system を無視するので、最初の user に入れる
      const sys = msgs.filter((m) => m.role === "system").map((m) => m.content).join("\n\n"), rest = msgs.filter((m) => m.role !== "system");
      msgs = rest.map((m, i) => (i === 0 && sys ? { ...m, content: `【指示】\n${sys}\n\n${m.content}` } : m));
    }
    const gptoss = /gpt-oss/.test(pv.model);
    try {
      const r = await fetch(pv.url, {
        method: "POST",
        headers: { "content-type": "application/json", authorization: `Bearer ${pv.key}` },
        body: JSON.stringify({
          model: pv.model, messages: msgs, stream, max_tokens: gptoss ? max_tokens + 1500 : max_tokens, temperature: asJson ? 0.1 : 0.4,
          ...(asJson && !pv.noSystem ? { response_format: { type: "json_object" } } : {}),
          ...(gptoss ? { reasoning_effort: "low" } : {}),
        }),
      });
      if (r.ok) { r.aiName = AI_NAMES[name]; return r; }
      errs.push(`${AI_NAMES[name]}: ${r.status} ${(await r.text()).slice(0, 120)}`);
    } catch (e) { errs.push(`${AI_NAMES[name]}: ${e.message}`); }
  }
  throw fail(502, "AI を呼べませんでした（" + errs.join(" ／ ") + "）");
}

// 分野（publish の SITE_DOMAIN → KV cfg:domain）。空なら医学。プロンプトの「医学」をその分野に置き換える
let domainCache = null;
async function siteDomain(env) {
  if (domainCache === null) { try { domainCache = (await env.KV.get("cfg:domain")) || ""; } catch { domainCache = ""; } }
  return domainCache;
}
function forDomain(text, d) {
  if (!d || d === "医学") return text;
  return text.replace(/医学部生/g, `${d}の受験者`).replace(/医学部の/g, `${d}の`).replace(/医学試験/g, `${d}の試験`)
    .replace(/一般的な医学知識/g, `一般的な${d}の知識`).replace(/医学的内容/g, "内容").replace(/医学的に/g, "内容に照らして").replace(/医学/g, d);
}
const FIX_SYSTEM_T = `あなたは医学試験問題データの整形係です。表示が崩れている1問を、元のExcelセルの内容から正しく作り直します。
規則:
- 医学的内容は変えない。分割・並べ替え・表記の統一だけを行う。
- セルが次の行に「続き」として分かれていたり、前の問題の一部が混ざっていたりする場合は、本来の1問として組み立て直す。
- 「正しいものを2つ選べ」などは answer に複数入れる。○×の文なら options は [{"id":"○","text":"正しい"},{"id":"×","text":"誤り"}]。
- answer は options の id の配列。元の解答から決められなければ ok=false（推測しない）。
- 各選択肢の expl は元の解説から移す。元にない場合だけ60字以内で補い、文頭に「（AI補足）」と付ける。
- 選択肢のない記述問題は kind="written"、options=[]、explanation の先頭に「【解答】…」を置く。
- 利用者のコメント（どこがおかしいか）を優先して直す。
- pattern には、元のセルの何が崩れていて、どういう決まりなら機械的（正規表現や分割規則）に直せるかを短く書く。rule_possible は、同じ崩れ方が他の問題にも出そうで、規則で直せそうなら true。
出力は {"ok":true,"kind":"past","stem":"","options":[{"id":"a","text":"","expl":""}],"answer":["a"],"explanation":"","hint":"","pattern":{"what":"","rule":"","rule_possible":true}} または {"ok":false,"reason":""} のJSONのみ。`;

// 報告の種類と、作り直す形式（コメントの先頭に［…］で残す。publish 時に未修正の報告を直すときにも読む）
const FORMATS = {
  auto: ["自動", "元のセルと利用者のコメントから、本来の出題形式を判断する。"],
  ox: ["○×", "○×（正誤）問題として作り直す。1つの文の正誤なら options は [{\"id\":\"○\",\"text\":\"正しい\"},{\"id\":\"×\",\"text\":\"誤り\"}]、answer は [\"○\"] か [\"×\"]。複数の文それぞれの正誤を問う問題なら、各文を選択肢 a,b,c… にして stem を「正しいものをすべて選べ。」とし、answer に正しい文の id をすべて入れる。"],
  single: ["1つ選ぶ", "正解が1つの選択問題として作り直す（answer は1つ）。"],
  multi: ["複数選ぶ", "正解が複数の選択問題として作り直す（stem に「2つ選べ」「すべて選べ」など数が分かる言い方を残す）。"],
  written: ["記述", "選択肢のない記述問題（kind=\"written\"、options=[]、explanation の先頭に「【解答】…」）として作り直す。"],
};
const reportTag = (mode, target) => (mode === "content" ? "［内容の訂正］" : `［形式→${FORMATS[target][0]}］`);
function parseTag(comment) {
  const m = String(comment || "").match(/^［(内容の訂正|形式→([^］]+))］/);
  if (!m) { // 以前の報告（種類の印が無い）はコメントの言葉から推し量る
    const t = String(comment || "");
    const fmt = /形式|記述扱い|○×|〇×|選択肢が(省略|ない|無い|崩れ|混ざ)|記述問題/.test(t);
    const target = /○×|〇×|正誤/.test(t) ? "ox" : /^\s*記述問題\s*$|記述問題に|記述にすべき/.test(t) ? "written" : "auto";
    return { mode: !fmt && /正解|正答|誤り|間違|正しくは|ではなく/.test(t) ? "content" : "format", target, text: t };
  }
  const target = Object.keys(FORMATS).find((k) => FORMATS[k][0] === m[2]) || "auto";
  return { mode: m[1] === "内容の訂正" ? "content" : "format", target, text: String(comment).slice(m[0].length) };
}

const CORRECT_SYSTEM_T = `あなたは医学試験問題の校閲者です。利用者が、問題文・選択肢・正解・解説の誤りを指摘しています。
規則:
- 指摘を医学的に検証する。指摘が正しい（または問題として成り立たない誤記がある）ときだけ、その箇所を訂正した版を作る。指摘と関係のない所は変えない。
- 指摘が誤り・根拠が不十分・判断できないときは ok=false とし、reason に「なぜ元のままでよいか／何が分からないか」を日本語で簡潔に書く（利用者に表示する）。
- 正解を変えたときは、各選択肢の expl もそれに合わせて直す。
- explanation の末尾に「【訂正】何をどう直したか（利用者の指摘による）」を1〜2文で付ける。note にも同じ内容を短く書く。
- answer は options の id の配列。○×問題の options は [{"id":"○","text":"正しい"},{"id":"×","text":"誤り"}]。
出力は {"ok":true,"kind":"past","stem":"","options":[{"id":"a","text":"","expl":""}],"answer":["a"],"explanation":"","hint":"","note":""} または {"ok":false,"reason":""} のJSONのみ。`;

async function aiFix(env, q, raw, comment) {
  const tag = parseTag(comment);
  const dom = await siteDomain(env);
  const sys = forDomain(tag.mode === "content" ? CORRECT_SYSTEM_T : FIX_SYSTEM_T + "\n- 作り直す形式: " + FORMATS[tag.target][1], dom);
  const user = JSON.stringify({ 利用者のコメント: tag.text, 現在の表示: {
    stem: q.stem, options: q.options, answer: q.answer, explanation: q.explanation, kind: q.kind }, 元のセル: raw });
  const r = await deepseek(env, [{ role: "system", content: sys }, { role: "user", content: user }], { json: true, max_tokens: 4000 });
  let d;
  try { d = JSON.parse((await r.json()).choices[0].message.content); } catch { return { ok: false, reason: "AIの応答を読めませんでした" }; }
  if (!d.ok) return { ok: false, reason: d.reason || "AIが修正できませんでした" };
  const kind = d.kind === "written" || tag.target === "written" ? "written" : (q.kind === "written" ? "past" : q.kind || "past");
  const data = {
    kind,
    stem: String(d.stem || ""), options: kind === "written" ? [] : (d.options || []).map((o) => ({ id: String(o.id), text: String(o.text || ""), expl: String(o.expl || "") })),
    answer: (d.answer || []).map(String), explanation: String(d.explanation || ""), hint: String(d.hint || q.hint || ""),
    _pattern: d.pattern && typeof d.pattern === "object" ? d.pattern : null, _comment: String(comment || "").slice(0, 500),
    _note: String(d.note || "").slice(0, 300),
  };
  const err = checkQuestion(data);
  return err ? { ok: false, reason: "AIの修正版が不完全でした（" + err + "）" } : { ok: true, data };
}

const ASK_SYSTEM_T = `あなたは医学部生の試験勉強を手伝うチューターです。
- 最初に渡す「学習ノート」（と講義資料）を第一の根拠にして答える。ノートと一般的な医学知識が食い違うときは、その旨をはっきり書く。
- 回答の末尾に、根拠を【ノート】（シート名や問題の出典）と【一般知識】に分けて短く示す。ノートにない内容は【一般知識】とし、確信が持てなければそう書く。
- 日本語で、簡潔に。箇条書きや表を使ってよい（Markdown）。`;

// ノートが長すぎるときは、質問に関係しそうな部分だけを順番どおりに残す（AI の入力上限・無料枠対策）
const CTX_LIMIT = { deepseek: 350000, shaar: 60000, groq: 20000 };
function fitCtx(ctx, query, limit) {
  if (ctx.length <= limit) return ctx;
  const chunks = []; let cur = "";
  for (const para of ctx.split("\n")) { if (cur.length + para.length > 1200 && cur) { chunks.push(cur); cur = ""; } cur += para + "\n"; }
  if (cur) chunks.push(cur);
  const grams = new Set(); const q = String(query || "").replace(/\s+/g, "");
  for (let i = 0; i < q.length - 1; i++) grams.add(q.slice(i, i + 2));
  const sc = chunks.map((c, i) => { let n = 0; for (const g of grams) if (c.includes(g)) n++; return { i, n: n / Math.sqrt(c.length + 200) }; });
  sc.sort((a, b) => b.n - a.n);
  const keep = new Set(); let tot = 0;
  for (const x of sc) { if (tot + chunks[x.i].length > limit) continue; keep.add(x.i); tot += chunks[x.i].length; }
  return "（長いため、質問に関係しそうな部分だけを抜粋しています）\n" + chunks.filter((_, i) => keep.has(i)).join("\n");
}
async function ask(env, body) {
  const subject = String(body.subject || "");
  const ctxAll = (await kget(env, "ctx:" + subject)) || "";
  const askSys = forDomain(ASK_SYSTEM_T, await siteDomain(env));
  const build = (name) => {
  const ctx = fitCtx(ctxAll, (body.question?.stem || "") + " " + (Array.isArray(body.messages) ? String(body.messages.at(-1)?.content || "") : ""), CTX_LIMIT[name] || 20000);
  const msgs = [{ role: "system", content: askSys }];
  if (ctx) {
    // ここまでは科目ごとに毎回同じ → DeepSeek のキャッシュが効く
    msgs.push({ role: "user", content: `以下は科目「${subject}」の学習ノートです。以降の質問はこれを前提にしてください。\n\n${ctx}` });
    msgs.push({ role: "assistant", content: "学習ノートを確認しました。質問をどうぞ。" });
  }
  const hist = Array.isArray(body.messages) ? body.messages.slice(-12) : [];
  const q = body.question;
  hist.forEach((m, i) => {
    let content = String(m.content || "").slice(0, 8000);
    if (i === 0 && q && m.role === "user") {
      content = `【いま解いている問題】\n${JSON.stringify({ 出典: q.label, 問題: q.stem, 選択肢: q.options, 正解: q.answer, 解説: q.explanation }, null, 0)}\n\n【質問】\n${content}`;
    }
    msgs.push({ role: m.role === "assistant" ? "assistant" : "user", content });
  });
  return msgs;
  };
  const r = await deepseek(env, build, { stream: true, max_tokens: 2500 });
  // DeepSeek の SSE を、本文だけのテキストストリームに変換
  const enc = new TextEncoder(), dec = new TextDecoder();
  let buf = "", got = 0, think = 0, finish = "";
  const ts = new TransformStream({
    transform(chunk, ctl) {
      buf += dec.decode(chunk, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop();
      for (const line of lines) {
        const t = line.trim();
        if (!t.startsWith("data:")) continue;
        const d = t.slice(5).trim();
        if (d === "[DONE]") continue;
        try {
          const j = JSON.parse(d), ch = j.choices?.[0], c = ch?.delta?.content;
          if (ch?.finish_reason) finish = ch.finish_reason;
          if (ch?.delta?.reasoning_content || ch?.delta?.reasoning) think += (ch.delta.reasoning_content || ch.delta.reasoning).length;
          if (c) { got += c.length; ctl.enqueue(enc.encode(c)); }
        } catch {}
      }
    },
    flush(ctl) { // 本文が1文字も来なかったときは、空のまま終わらせず理由を返す（原因: 思考だけで上限に達した／本文が空で終了 など）
      if (!got) ctl.enqueue(enc.encode(think
        ? "（AIが考える途中で上限に達し、回答が出ませんでした。もう一度送るか、質問を短くしてみてください）"
        : `（AIから本文が返りませんでした${finish ? "（終了理由: " + finish + "）" : ""}。もう一度送ってください）`));
    },
  });
  return new Response(r.body.pipeThrough(ts), { headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" } });
}

// ====================================================================== R2
function r2Max(env) { return Math.round((Number(env.R2_MAX_GB) || 8) * 2 ** 30); }
async function r2List(env) {
  const out = []; let cursor;
  do {
    const r = await env.R2.list({ prefix: "pdf/", cursor, limit: 1000 });
    for (const o of r.objects) out.push({ id: o.key.slice(4), size: o.size });
    cursor = r.truncated ? r.cursor : undefined;
  } while (cursor);
  return out;
}

// ====================================================================== 管理（publish.sh から）
async function admin(req, env, url) {
  const tok = (req.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
  if (!env.ADMIN_TOKEN || tok !== env.ADMIN_TOKEN) throw fail(401, "admin token が違います");
  const p = url.pathname.slice(6), M = req.method;
  if (p === "/pdfs" && M === "POST") { // 一覧をまとめて更新（書き込み1回）
    const b = await req.json(), ids = new Set(JSON.parse((await kget(env, "cfg:pdfs")) || "[]"));
    for (const x of b.add || []) ids.add(x);
    for (const x of b.del || []) ids.delete(x);
    await kput(env, "cfg:pdfs", JSON.stringify([...ids]));
    return json({ ok: true, n: ids.size });
  }
  if (p === "/pdfs" && M === "GET") {
    return json({ ids: JSON.parse((await kget(env, "cfg:pdfs")) || "[]") });
  }
  if (p.startsWith("/pdf/") && M === "PUT") {
    const id = p.slice(5);
    if (!/^[0-9a-f]{8,40}$/.test(id)) throw fail(400, "不正な ID");
    const parts = Number(url.searchParams.get("parts")) || 1, k = Number(url.searchParams.get("part")) || 0;
    if (parts > 1) { // 大きな PDF は分けて届く。最後の分が届いたら一覧に載せる
      const buf = await req.arrayBuffer();
      await putBlob(env, `pdf:${id}:${k}`, buf);
      if (k < parts - 1) return json({ ok: true });
      await kput(env, "pdfn:" + id, JSON.stringify({ n: parts, size: Number(url.searchParams.get("size")) || 0 }));
    } else await putBlob(env, "pdf:" + id, await req.arrayBuffer());
    if (url.searchParams.get("nolist")) return json({ ok: true }); // 一覧はあとでまとめて更新（KV の書き込み回数の節約）
    try { // 一覧に載せられなくても資料は使える（上限が戻ったあとの publish で整う）
      const ids = new Set(JSON.parse((await kget(env, "cfg:pdfs")) || "[]")); ids.add(id);
      await kput(env, "cfg:pdfs", JSON.stringify([...ids]));
    } catch (e) {}
    return json({ ok: true });
  }
  if (p.startsWith("/pdf/") && M === "DELETE") { // 使わなくなった抜粋 PDF・R2 に移した PDF を KV から消す（容量の節約）
    const id = p.slice(5);
    if (!/^[0-9a-f]{8,40}$/.test(id)) throw fail(400, "不正な ID");
    const meta = JSON.parse((await kget(env, "pdfn:" + id)) || "null");
    if (meta) { for (let k = 0; k < meta.n; k++) await kdel(env, `pdf:${id}:${k}`); await kdel(env, "pdfn:" + id); }
    await kdel(env, "pdf:" + id);
    if (url.searchParams.get("nolist")) return json({ ok: true });
    const ids = new Set(JSON.parse((await kget(env, "cfg:pdfs")) || "[]")); ids.delete(id);
    await kput(env, "cfg:pdfs", JSON.stringify([...ids]));
    return json({ ok: true });
  }
  // ------------------------------------------------ R2（大きな資料の置き場。無料枠を超えないよう、合計サイズに上限を設ける）
  if (p === "/r2" && M === "GET") {
    if (!env.R2) return json({ enabled: false });
    return json({ enabled: true, max: r2Max(env), items: await r2List(env) });
  }
  if (p.startsWith("/r2/")) {
    if (!env.R2) throw fail(503, "R2 が設定されていません（.env の R2_BUCKET → ./publish.sh）");
    const id = p.slice(4);
    if (!/^[0-9a-f]{8,40}$/.test(id)) throw fail(400, "不正な ID");
    const key = "pdf/" + id, q = url.searchParams;
    if (M === "DELETE") { await env.R2.delete(key); return json({ ok: true }); }
    if (M === "POST" && q.get("start") !== null) { // 分割アップロードの開始（ここで上限を確かめる）
      const size = Number(q.get("size")) || 0, items = await r2List(env);
      const used = items.filter((x) => x.id !== id).reduce((a, x) => a + x.size, 0);
      if (used + size > r2Max(env)) throw fail(507, `R2 の上限（${(r2Max(env) / 2 ** 30).toFixed(2)}GB）を超えるので置きません（使用中 ${(used / 2 ** 30).toFixed(2)}GB）`);
      const up = await env.R2.createMultipartUpload(key, { httpMetadata: { contentType: "application/pdf" } });
      return json({ upload: up.uploadId });
    }
    if (M === "PUT" && q.get("upload")) {
      const up = env.R2.resumeMultipartUpload(key, q.get("upload"));
      const part = await up.uploadPart(Number(q.get("part")), req.body);
      return json({ part: part.partNumber, etag: part.etag });
    }
    if (M === "POST" && q.get("complete")) {
      const up = env.R2.resumeMultipartUpload(key, q.get("complete"));
      const { parts = [] } = await req.json();
      await up.complete(parts.map((x) => ({ partNumber: x.part, etag: x.etag })));
      return json({ ok: true });
    }
    if (M === "POST" && q.get("abort")) { await env.R2.resumeMultipartUpload(key, q.get("abort")).abort().catch(() => {}); return json({ ok: true }); }
  }
  // 全科目検索用の文字。変わったまとまり（チャンク）だけを入れ替える（D1 の書き込みは1日10万行まで）
  if (p.startsWith("/stext2/")) {
    const subj = decodeURIComponent(p.slice(8));
    await env.DB.prepare("CREATE TABLE IF NOT EXISTS stext_chunks (cid TEXT PRIMARY KEY, subject TEXT NOT NULL, f TEXT, p INTEGER, t TEXT)").run();
    if (M === "GET") {
      const { results } = await env.DB.prepare("SELECT cid FROM stext_chunks WHERE subject = ?").bind(subj).all();
      return json({ cids: results.map((r) => r.cid) });
    }
    if (M === "POST") {
      const body = await req.json(), st = [];
      for (const c of body.del || []) st.push(env.DB.prepare("DELETE FROM stext_chunks WHERE cid = ?").bind(String(c)));
      for (const r of body.add || []) st.push(env.DB.prepare("INSERT OR REPLACE INTO stext_chunks (cid, subject, f, p, t) VALUES (?,?,?,?,?)").bind(String(r.cid), subj, String(r.f), Number(r.p) || 1, String(r.t || "").slice(0, 200000)));
      for (let i = 0; i < st.length; i += 100) await env.DB.batch(st.slice(i, i + 100));
      // 以前の1ページ1行の表は消す（行ごとに消すと書き込みに数えられるので、表ごと消す）
      await env.DB.prepare("DROP TABLE IF EXISTS stext_rows").run();
      return json({ ok: true });
    }
  }
  // 単語帳の seed（glossary/*.json）。サイトで直した・消したもの（src='user'）は上書きしない
  if (p === "/gloss") {
    await ensureGloss(env);
    if (M === "GET") {
      const { results } = await env.DB.prepare("SELECT id, src, h FROM gloss").all();
      return json({ items: results });
    }
    if (M === "POST") {
      const b = await req.json(), st = [];
      for (const e of b.put || []) st.push(env.DB.prepare(`INSERT INTO gloss (id, term, aliases, kind, tags, short, body, refs, src, h, deleted, by, updated, en) VALUES (?1,?2,?3,?4,?5,?6,?7,'[]','seed',?8,0,'publish',?9,?10)
        ON CONFLICT(id) DO UPDATE SET term=?2, aliases=?3, kind=?4, tags=?5, short=?6, body=?7, h=?8, updated=?9, en=?10 WHERE gloss.src = 'seed'`)
        .bind(String(e.id), String(e.term || "").slice(0, 120), glossList(e.aliases, 30, 80), String(e.kind || "").slice(0, 20), glossList(e.tags, 10, 30), String(e.short || "").slice(0, 200), String(e.body || "").slice(0, 8000), String(e.h || ""), now(), String(e.en || "").slice(0, 200)));
      for (const id of b.del || []) st.push(env.DB.prepare("DELETE FROM gloss WHERE id = ? AND src = 'seed'").bind(String(id)));
      for (let i = 0; i < st.length; i += 100) await env.DB.batch(st.slice(i, i + 100));
      return json({ ok: true, n: st.length });
    }
  }
  if (p === "/site" && M === "GET") { // R2 に置いた科目データの一覧
    if (!env.R2) return json({ enabled: false, items: [] });
    const items = []; let cursor;
    do { const r = await env.R2.list({ prefix: "site/", cursor, limit: 1000 }); items.push(...r.objects.map((o) => ({ name: o.key.slice(5), size: o.size, at: o.uploaded.getTime() }))); cursor = r.truncated ? r.cursor : null; } while (cursor);
    return json({ enabled: true, items });
  }
  if (p.startsWith("/site/")) {
    if (!env.R2) throw fail(503, "R2 が設定されていません");
    const name = p.slice(6);
    if (!SITE_RE.test(name)) throw fail(400, "不正な名前");
    if (M === "DELETE") { await env.R2.delete("site/" + name); return json({ ok: true }); }
    if (M === "PUT") { await env.R2.put("site/" + name, req.body, { httpMetadata: { contentType: "application/json" } }); return json({ ok: true }); }
  }
  if (p === "/pinpages" && M === "GET") { // 📌 されたページ（抜粋 PDF に必ず入れる）
    const out = [];
    for (const t of ["slide_pins", "res_pins", "opt_pins"]) {
      try { const { results } = await env.DB.prepare(`SELECT file, page FROM ${t}`).all(); out.push(...results.map((r) => [r.file, r.page])); } catch (e) {}
    }
    return json({ pins: out });
  }
  if (p === "/flush" && M === "POST") return json({ ok: true, ...(await flushBlobs(env)) });
  if (p === "/imgs" && M === "GET") {
    return json({ ids: JSON.parse((await kget(env, "cfg:imgs")) || "[]") });
  }
  if (p === "/imgs" && M === "POST") { // 一覧への登録はまとめて1回（KV の書き込み回数を節約）
    const { ids = [] } = await req.json();
    const all = new Set(JSON.parse((await kget(env, "cfg:imgs")) || "[]")); ids.forEach((x) => all.add(x));
    await kput(env, "cfg:imgs", JSON.stringify([...all]));
    return json({ ok: true });
  }
  if (p.startsWith("/img/") && M === "PUT") {
    const id = p.slice(5);
    if (!/^[0-9a-f]{8,40}$/.test(id)) throw fail(400, "不正な ID");
    await env.KV.put("img:" + id, await req.arrayBuffer(), { metadata: { type: req.headers.get("content-type") || "image/jpeg" } });
    return json({ ok: true });
  }
  if (p === "/contrib" && M === "GET") {
    await contribMigrate(env);
    const { results } = await env.DB.prepare("SELECT * FROM contribs WHERE status != 'uploading' ORDER BY at").all();
    return json({ items: results.map((r) => ({ ...r, files: JSON.parse(r.files || "[]") })) });
  }
  if (p.startsWith("/contrib/") && M === "GET") {
    const m = p.match(/^\/contrib\/([0-9a-f]{12})\/(\d+)(?:\/(\d+))?$/);
    if (!m) throw fail(400, "不正な ID");
    const b = await kgetBuf(env, m[3] === undefined ? `contrib:${m[1]}:${m[2]}` : `contrib:${m[1]}:${m[2]}:${m[3]}`);
    if (!b) throw fail(404, "ファイルがありません");
    return new Response(b, { headers: { "content-type": "application/octet-stream" } });
  }
  if (p === "/contrib/report" && M === "POST") { // ビルド結果（問題数・統合数）を書き戻す
    await contribMigrate(env);
    const { items = [] } = await req.json();
    for (const it of items) {
      if (Array.isArray(it.purge) && it.purge.length) { // 取り込み済みの「問題」PDFは、サイト側の保存から消す（publish したPCには残る）
        const r = await env.DB.prepare("SELECT files FROM contribs WHERE id = ?").bind(String(it.id)).first();
        if (r) {
          const fs = JSON.parse(r.files || "[]");
          for (const n of it.purge) if (fs[n] && !fs[n].purged) { for (const key of blobKeys(it.id, n, fs[n])) await kdel(env, key); fs[n].purged = true; }
          await env.DB.prepare("UPDATE contribs SET files = ? WHERE id = ?").bind(JSON.stringify(fs), String(it.id)).run();
        }
      }
      if (it.touch) { await env.DB.prepare("UPDATE contribs SET built = ? WHERE id = ?").bind(now(), String(it.id)).run(); continue; }
      await env.DB.prepare(`UPDATE contribs SET status = CASE WHEN status IN ('pending', 'failed', 'active') THEN ?2 ELSE status END,
        n_q = ?3, n_new = ?4, n_merged = ?5, msg = ?6, built = ?7 WHERE id = ?1`)
        .bind(String(it.id), it.ok === false ? "failed" : "active", Number(it.n_q) || 0, Number(it.n_new) || 0, Number(it.n_merged) || 0,
          String(it.msg || "").slice(0, 2000), now()).run();
    }
    return json({ ok: true });
  }
  if (p === "/watch" && M === "GET") {
    return json(JSON.parse((await kget(env, "cfg:watch")) || "{}"));
  }
  if (p.startsWith("/cfg/")) { // publish からの汎用データ（stext/〔科目〕＝スライド検索用の文字、slide_problems、refetch、materials、qgen など）
    const name = decodeURIComponent(p.slice(5));
    if (!/^[\w\-\/\u3000-\u9fff\uff00-\uffef]{1,120}$/.test(name)) throw fail(400, "不正な名前");
    const key = name.startsWith("stext/") ? "stext:" + name.slice(6) : "cfg:" + name;
    if (M === "GET") return json({ value: JSON.parse((await kget(env, key)) || "null") });
    if (M === "PUT") {
      await kput(env, key, await req.text());
      if (name.startsWith("stext/")) {
        try {
          const l = new Set(JSON.parse((await kget(env, "cfg:stext_list")) || "[]")); l.add(name.slice(6));
          await kput(env, "cfg:stext_list", JSON.stringify([...l]));
        } catch (e) {}
      }
      return json({ ok: true });
    }
  }
  if (p === "/watch/report" && M === "POST") {
    const b = await req.json();
    await kput(env, "cfg:watch_found", JSON.stringify({ found: b.found || {}, status: (b.status || []).slice(0, 10), at: now() }));
    return json({ ok: true });
  }
  if (p === "/pin/reset" && M === "POST") { // 忘れた PIN の解除（次のログインで再設定）
    const b = await req.json();
    await env.DB.prepare("DELETE FROM users WHERE user = ?").bind(String(b.user || "")).run();
    return json({ ok: true });
  }
  if (p === "/config" && M === "PUT") {
    const b = await req.json();
    if (b.access_hash) await kput(env, "cfg:access_hash", b.access_hash);
    if (typeof b.owner === "string") await kput(env, "cfg:owner", b.owner);
    if (typeof b.domain === "string") await kput(env, "cfg:domain", b.domain);
    return json({ ok: true });
  }
  if (p.startsWith("/context/") && M === "PUT") {
    const subject = decodeURIComponent(p.slice(9));
    await kput(env, "ctx:" + subject, await req.text());
    return json({ ok: true });
  }
  if (p === "/export" && M === "GET") {
    const ov = await env.DB.prepare("SELECT * FROM overrides").all();
    const rp = await env.DB.prepare("SELECT * FROM reports ORDER BY at").all();
    const sp = await env.DB.prepare("SELECT * FROM supplements ORDER BY at").all();
    const fmt = (t) => new Date(t + 9 * 3600e3).toISOString().slice(0, 16).replace("T", " ");
    return json({
      ai: (await kget(env, "cfg:ai")) || "",
      overrides: ov.results.map((r) => ({ ...r, data: JSON.parse(r.data) })),
      reports: rp.results,
      supplements: sp.results.map((r) => ({ ...r, at_text: fmt(r.at) })),
    });
  }
  if (p === "/supplements/merged" && M === "POST") {
    const { ids = [] } = await req.json();
    for (const id of ids) await env.DB.prepare("UPDATE supplements SET merged = 1 WHERE id = ?").bind(Number(id)).run();
    return json({ ok: true });
  }
  // publish 時：修正版の無い報告を AI で直す（「報告だけ」で送られたもの）
  if (p === "/reports/fix" && M === "POST") {
    const b = await req.json();
    const r = await env.DB.prepare("SELECT * FROM reports WHERE id = ?").bind(Number(b.id)).first();
    if (!r) throw fail(404, "報告が見つかりません");
    const fixed = await aiFix(env, b.question || {}, b.raw || {}, r.comment || "");
    if (!fixed.ok) return json({ ok: false, reason: fixed.reason });
    await putOverride(env, r.qid, fixed.data, "ai", b.raw_hash || r.raw_hash, r.by || "publish");
    return json({ ok: true, data: fixed.data });
  }
  if (p === "/reports/close" && M === "POST") {
    const { ids = [] } = await req.json();
    for (const id of ids) await env.DB.prepare("UPDATE reports SET status = 'closed' WHERE id = ?").bind(Number(id)).run();
    return json({ ok: true });
  }
  throw fail(404, "not found");
}
