// 医学クイズ — 暗号化された問題データをブラウザで復号して出題する。

// 同じ github.io の下に複数のサイトを置くと、ブラウザの保存領域（パスワード・進捗など）が共有されてしまうので、
// サイトごとに名前を分ける（本体のサイトは今までどおりの名前）。SITE_NS は data/meta.json を読んだあとに決まる
let SITE_NS = "";
const wrapStore = (st) => ({ getItem: (k) => st.getItem(SITE_NS + k), setItem: (k, v) => st.setItem(SITE_NS + k, v), removeItem: (k) => st.removeItem(SITE_NS + k) });
const lsx = wrapStore(window.localStorage), ssx = wrapStore(window.sessionStorage);
const siteTitle = () => S.meta?.title || "医学クイズ";
// Worker（任意）があれば：ユーザー名で進捗を同期／不備報告とその場修正／AIに質問／AI補足。

const KIND = { past: "定期試験過去問", kokushi: "国試過去問", cbt: "CBT過去問", original: "オリジナル", written: "記述", disease: "見取り図", exam: "検査", lecture: "AI講義", slide: "講義スライド問題" };
const HIDDEN_KINDS = new Set(["kokushi", "cbt"]); // 用意だけしてまだ表示しない（.env の SHOW_KINDS=kokushi,cbt で表示）
const EX_MODES = { single: "単独表示", prefer: "優先表示", parallel: "並列表示" };
const SHORT_EX = 15; // これ以下の短い解説は、ほかに詳しい解説があれば使わない
const INTERVAL_DAYS = [0, 1, 2, 4, 8, 16, 32];
const LS = { pw: "mq.pw", user: "mq.user", set: "mq.settings.v1", oldProg: "mq.progress.v1" };
const ACCESS_SALT = "med-quiz-access-v1", ACCESS_ITER = 100000;

const S = {
  meta: null, key: null, index: null, subjects: {}, byId: {}, orig: {},
  user: "", access: "", pin: "", names: [], api: null, online: false,
  progress: {}, dirty: new Set(), all: {}, sups: [], qa: [], pins: {}, optpins: {}, mposts: [], curSubject: null, chats: {},
  settings: Object.assign({ n: 5, kinds: {}, units: {}, srcs: {}, srcSim: false, exMode: "prefer", exUser: "", newPct: 70 }, load(LS.set, {})),
  contrib: [], removed: new Set(), hidden: {},
  session: null, view: "lock",
};

// ---------------------------------------------------------------- utils
function load(k, d) { try { return JSON.parse(lsx.getItem(k)) ?? d; } catch { return d; } }
function save(k, v) { try { lsx.setItem(k, JSON.stringify(v)); } catch {} }
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const b64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
const shuffle = (a) => { for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } return a; };
const now = () => Date.now();
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.hidden = false; clearTimeout(t._h); t._h = setTimeout(() => (t.hidden = true), 2600); }
const app = () => $("#app");
const progKey = () => "mq.progress.v2:" + S.user;
function md(src) { // Markdown → HTML（見出し・太字/斜体・コード・箇条書き(入れ子)・表・引用・リンク）
  const inline = (t) => {
    const codes = [];
    t = esc(t).replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return "\u0000" + (codes.length - 1) + "\u0000"; });
    t = t.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/__(.+?)__/g, "<b>$1</b>")
      .replace(/(^|[^*\w])\*([^*\s][^*]*?)\*(?![*\w])/g, "$1<i>$2</i>").replace(/~~(.+?)~~/g, "<s>$1</s>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    return t.replace(/\u0000(\d+)\u0000/g, (_, i) => "<code>" + codes[i] + "</code>");
  };
  const list = (items) => {
    let h = "", st = [];
    for (const it of items) {
      while (st.length && it.ind < st[st.length - 1].ind) h += "</li></" + st.pop().t + ">";
      if (!st.length || it.ind > st[st.length - 1].ind) { h += "<" + it.t + ">"; st.push({ t: it.t, ind: it.ind }); }
      else { h += "</li>"; if (st[st.length - 1].t !== it.t) { h += "</" + st.pop().t + "><" + it.t + ">"; st.push({ t: it.t, ind: it.ind }); } }
      h += "<li>" + inline(it.text);
    }
    while (st.length) h += "</li></" + st.pop().t + ">";
    return h;
  };
  const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
  const L = String(src ?? "").replace(/\r/g, "").split("\n");
  let out = "", i = 0, para = [];
  const flush = () => { if (para.length) { out += "<p>" + para.map(inline).join("<br>") + "</p>"; para = []; } };
  while (i < L.length) {
    const l = L[i];
    let m;
    if (/^\s*```/.test(l)) {
      flush(); const buf = []; i++;
      while (i < L.length && !/^\s*```/.test(L[i])) buf.push(L[i++]);
      i++; out += "<pre class=\"code\"><code>" + esc(buf.join("\n")) + "</code></pre>"; continue;
    }
    if (!l.trim()) { flush(); i++; continue; }
    if ((m = l.match(/^\s{0,3}(#{1,6})\s+(.*)$/))) { flush(); out += `<h${m[1].length <= 2 ? 4 : 5}>${inline(m[2])}</h${m[1].length <= 2 ? 4 : 5}>`; i++; continue; }
    if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(l)) { flush(); out += "<hr>"; i++; continue; }
    if (l.includes("|") && i + 1 < L.length && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(L[i + 1])) {
      flush(); const head = cells(l); i += 2; const rows = [];
      while (i < L.length && L[i].includes("|") && L[i].trim()) rows.push(cells(L[i++]));
      out += `<div class="tbl"><table><tr>${head.map((c) => `<th>${inline(c)}</th>`).join("")}</tr>` +
        rows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("") + "</table></div>"; continue;
    }
    if (/^\s*>/.test(l)) {
      flush(); const buf = [];
      while (i < L.length && /^\s*>/.test(L[i])) buf.push(L[i++].replace(/^\s*>\s?/, ""));
      out += "<blockquote>" + buf.map(inline).join("<br>") + "</blockquote>"; continue;
    }
    if (/^\s*([-*+・]|\d+[.)])\s+/.test(l)) {
      flush(); const items = [];
      while (i < L.length && (m = L[i].match(/^(\s*)([-*+・]|\d+[.)])\s+(.*)$/))) {
        items.push({ ind: m[1].replace(/\t/g, "  ").length, t: /\d/.test(m[2]) ? "ol" : "ul", text: m[3] }); i++;
      }
      out += list(items); continue;
    }
    para.push(l.trim()); i++;
  }
  flush();
  return `<div class="md">${out}</div>`;
}

// ---------------------------------------------------------------- crypto
async function pbkdf2Key(pw) {
  const base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pw), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", salt: b64(S.meta.salt), iterations: S.meta.iter, hash: "SHA-256" },
    base, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
}
async function accessToken(pw) {
  const base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pw), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits({ name: "PBKDF2", salt: new TextEncoder().encode(ACCESS_SALT), iterations: ACCESS_ITER, hash: "SHA-256" }, base, 256);
  return [...new Uint8Array(bits)].map((x) => x.toString(16).padStart(2, "0")).join("");
}
async function pinToken(pin, user) {
  const base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pin), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits({ name: "PBKDF2", salt: new TextEncoder().encode("med-quiz-pin-v1:" + user), iterations: 100000, hash: "SHA-256" }, base, 256);
  return [...new Uint8Array(bits)].map((x) => x.toString(16).padStart(2, "0")).join("");
}
function askPin(mode, msg = "") { // mode: new | enter | change → PIN 文字列 / null（あとで）
  return new Promise((res) => {
    const title = { new: "PIN を決める", enter: "PIN を入力", change: "PIN を変更" }[mode];
    const note = {
      new: `「${esc(S.user)}」は、まだ PIN が登録されていません。この名前を自分だけが使えるよう、PIN（4文字以上。数字でも可）を決めてください。<b>別の人の名前を間違えて入力していないか</b>も確認してください。`,
      enter: `「${esc(S.user)}」の PIN を入力してください。ユーザー名を打ち間違えている場合は「戻る」から入り直してください。`,
      change: `新しい PIN を入力してください。`,
    }[mode];
    app().innerHTML = `<form class="card lock" id="pf"><h2 style="margin-top:0">${title}</h2><p class="small">${note}</p>
      <input type="password" id="p1" autocomplete="${mode === "enter" ? "current-password" : "new-password"}" minlength="4" maxlength="32" required>
      ${mode !== "enter" ? `<label class="field">もう一度</label><input type="password" id="p2" autocomplete="new-password" minlength="4" maxlength="32" required>` : ""}
      <p class="small" id="pm" style="color:#c0392b">${esc(msg)}</p>
      <div class="row end"><button type="button" id="pc">${mode === "enter" ? "戻る" : "あとで（この端末だけで使う）"}</button><button class="primary">決定</button></div></form>`;
    $("#p1").focus();
    $("#pc").onclick = () => res(null);
    $("#pf").onsubmit = (e) => {
      e.preventDefault();
      if ($("#p2") && $("#p2").value !== $("#p1").value) { $("#pm").textContent = "2つの PIN が一致しません。"; return; }
      res($("#p1").value);
    };
  });
}
async function open(blob, key = S.key) {
  const buf = await crypto.subtle.decrypt({ name: "AES-GCM", iv: b64(blob.iv) }, key, b64(blob.ct));
  const stream = new Blob([buf]).stream().pipeThrough(new DecompressionStream("gzip"));
  return JSON.parse(await new Response(stream).text());
}

// ---------------------------------------------------------------- API
// サーバーに書き込めない（D1・KV の上限、不調、オフライン）ときに、端末に保管してあとで送れる操作
const QUEUE_OK = (m, p) => m !== "GET" && /^\/api\/(override|fname|optpin|slidepin|respin|qlink|resassign|watch|refetch|aicfg|qgen|memopost|qa|supplement|slidenote|gloss)(\?|$)/.test(p)
  && !(m === "POST" && /^\/api\/memopost(\?|$)/.test(p)); // メモの新規作成は別の仕組み（memoSaveOrQueue）
async function call(method, path, body, raw = false, opt = {}) {
  let r;
  try {
    r = await fetch(S.api + path, {
      method, body: body ? JSON.stringify(body) : undefined,
      headers: { "content-type": "application/json", "x-access": S.access, "x-user": encodeURIComponent(S.user), "x-pin": S.pin || "" },
    });
  } catch (e) {
    if (!opt.noQueue && QUEUE_OK(method, path)) return queueApi(method, path, body, "offline");
    throw e;
  }
  if (!r.ok && !raw && !opt.noQueue && QUEUE_OK(method, path) && (r.status === 429 || r.status >= 500))
    return queueApi(method, path, body, (await r.clone().json().catch(() => ({}))).error || `HTTP ${r.status}`);
  if (raw) { if (!r.ok) throw Object.assign(new Error((await r.json().catch(() => ({}))).error || r.status), { status: r.status }); return r; }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(d.error || `HTTP ${r.status}`), { status: r.status });
  return d;
}

// ---------------------------------------------------------------- boot / login
async function boot() {
  try { S.meta = await (async () => { for (let i = 0; ; i++) { try { const r = await fetch("data/meta.json", { cache: "no-store" }); if (!r.ok) throw 0; return await r.json(); } catch (e) { if (i >= 2) throw e; await new Promise((res) => setTimeout(res, 1500)); } } })(); }
  catch { app().innerHTML = `<div class="card">問題データ（data/meta.json）が見つかりません。publish.sh でビルドしてください。</div>`; return; }
  SITE_NS = S.meta.site && S.meta.site !== "main" ? S.meta.site + ":" : "";
  $("#title").textContent = siteTitle();
  loadSites();
  const pw = lsx.getItem(LS.pw) || ssx.getItem(LS.pw);
  const user = lsx.getItem(LS.user);
  try {
    if (pw && user && (await unlock(pw, user, false))) return;
  } catch (e) { return bootError(e); }
  renderLock();
}
function bootError(e) { // 「読み込み中…」のまま止まらないように、原因を出す
  console.error(e);
  app().innerHTML = `<div class="card"><h3>読み込みに失敗しました</h3><p class="small">${esc(String(e?.message || e?.name || e))}</p>
    <p class="small muted">サイトの更新（publish）の直後や、サーバーの一時的な不調のことがあります。数分待ってから再読み込みしてください。</p>
    <p><button id="be-retry">再読み込み</button> <button class="ghost" id="be-out">ログインし直す</button></p></div>`;
  $("#be-retry").onclick = () => location.reload();
  $("#be-out").onclick = () => { lsx.removeItem(LS.pw); ssx.removeItem(LS.pw); location.reload(); };
}

// 科目データの読み込み。publish 直後の入れ替わり中は、新旧のファイルが混ざって読めないことがあるので、
// 少し待って取り直す → それでもだめなら、この端末に残っている前回のデータを使う
const DATA_CACHE = "mq-data-v1";
async function loadSubject(file, v, base = "data/") {
  let last; const ck = "data/" + file.replace(/_[0-9a-f]{10}\.json$/, ".json"); // 端末内の控え（名前のハッシュ部分は除く）
  for (let i = 0; i < 4; i++) {
    try {
      const r = await fetch(base === "data/" ? `data/${file}?v=${v}${i ? "&r=" + Date.now() : ""}` : base + file, { cache: i ? "reload" : "default" });
      if (!r.ok) throw new Error(`科目データ ${file}: HTTP ${r.status}`);
      const txt = await r.text(), b = await open(JSON.parse(txt));
      caches?.open(DATA_CACHE).then((c) => c.put(ck, new Response(txt))).catch(() => {});
      return b;
    } catch (e) { last = e; await new Promise((res) => setTimeout(res, 1500 * (i + 1))); }
  }
  try { // 前回読めたもの（鍵は publish をまたいで同じなので復号できる）
    const c = await (await caches.open(DATA_CACHE)).match(ck);
    if (c) { const b = await open(JSON.parse(await c.text())); S.staleData = true; return b; }
  } catch (e) {}
  throw new Error(`科目データを読めませんでした（publish の直後なら数分後に直ります）: ${last?.message || last}`);
}
async function unlock(pw, user, remember) {
  try {
    const key = await pbkdf2Key(pw);
    await open(S.meta.check, key);
    S.key = key;
  } catch { return false; }
  S.user = user.trim();
  lsx.setItem(LS.user, S.user);
  if (remember) lsx.setItem(LS.pw, pw); else ssx.setItem(LS.pw, pw);
  S.index = await open(S.meta.index);
  const v = S.meta.build;
  const failed = [];
  await Promise.all(S.index.subjects.map(async (s) => {
    let b;
    try {
      const base = s.r2 && S.index.data ? S.index.data : "data/"; // R2 に置いた科目は Worker から
      b = await loadSubject(s.file, v, base);
      for (const f of b.more || []) b.questions.push(...(await loadSubject(f, v, base)).questions); // 大きい科目は分割されている
    } catch (e) { console.error(e); failed.push(s.name); b = { subject: s.name, units: [], questions: [], slides: {} }; }
    const show = new Set(S.index.show_kinds || []);
    S.hidden[s.name] = b.questions.filter((q) => HIDDEN_KINDS.has(q.kind) && !show.has(q.kind));
    b.questions = b.questions.filter((q) => !HIDDEN_KINDS.has(q.kind) || show.has(q.kind));
    S.subjects[s.name] = b;
    for (const q of b.questions) { S.byId[q.id] = q; S.orig[q.id] = JSON.parse(JSON.stringify(q)); }
  }));
  // 端末内の進捗（旧形式からの引き継ぎを含む）
  S.progress = load(progKey(), null);
  if (!S.progress) { S.progress = load(LS.oldProg, {}); save(progKey(), S.progress); lsx.removeItem(LS.oldProg); }
  S.allSubjects = S.index.subjects;
  S.index.subjects = S.index.subjects.filter((s) => S.subjects[s.name].questions.length);
  if (failed.length) setTimeout(() => toast(`読み込めなかった科目: ${failed.join("、")}（ほかの科目は使えます。publish の直後なら数分後に再読み込み）`), 500);
  S.api = S.index.api || null;
  if (S.api) { S.access = await accessToken(pw); await connect(); }
  applyRemoved();
  $("#nav-home").hidden = false; $("#nav-settings").hidden = false; $("#nav-gloss").hidden = false;
  glossLoadCache();
  renderHome();
  if (S.staleData) toast("サイトの更新中のため、一部は前回のデータで表示しています。数分後に再読み込みしてください。");
  return true;
}

async function connect() {
  try {
    S.pin = lsx.getItem("mq.pin:" + S.user) || "";
    let st = (await call("GET", "/api/ping")).pin, msg = "";
    for (let i = 0; st !== "ok" && i < 5; i++) {
      const pin = await askPin(st === "none" ? "new" : "enter", msg);
      if (pin === null) {
        if (st === "bad") { lsx.removeItem(LS.pw); ssx.removeItem(LS.pw); location.reload(); await new Promise(() => {}); }
        throw new Error("PIN が未設定です");
      }
      S.pin = await pinToken(pin, S.user);
      if (st === "none") await call("POST", "/api/pin", { pin: S.pin });
      st = (await call("GET", "/api/ping")).pin;
      msg = st === "ok" ? "" : "PIN が違います。";
    }
    if (st !== "ok") throw new Error("PIN が確認できません");
    lsx.setItem("mq.pin:" + S.user, S.pin);
    S.online = true;
    await Promise.all([pullProgress(), pullOverrides(), pullSups(), pullQa(), pullPins(), pullContrib(), pullOptPins().catch(() => {}), pullMemoPosts().catch(() => {}),
      pullRes().catch(() => {}), pullResPins().catch(() => {}), pullFnames().catch(() => {}), pullLinks().catch(() => {}), pullGloss().catch(() => {})]);
    await replayQueued(); applyRes(); applyLinks(); flushOutbox();
    await pushProgress(true);
  } catch (e) {
    S.online = false;
    toast("同期サーバーに接続できません（この端末だけで記録します）: " + e.message);
  }
}

function renderLock() {
  setTitle(siteTitle());
  app().innerHTML = `<form class="card lock" id="f">
    <h2 style="margin-top:0">ログイン</h2>
    <label class="field">ユーザー名（進捗はユーザーごと。別の端末でも同じ名前で）</label>
    <input id="user" autocomplete="username" value="${esc(lsx.getItem(LS.user) || "")}" maxlength="32" required>
    <label class="field">パスワード</label>
    <input type="password" id="pw" autocomplete="current-password" required>
    <label class="small"><input type="checkbox" id="rem" checked> この端末で記憶する</label>
    <div class="row end" style="margin-top:10px"><button class="primary">開く</button></div>
    <p class="small muted" id="msg"></p></form>`;
  (lsx.getItem(LS.user) ? $("#pw") : $("#user")).focus();
  $("#f").onsubmit = async (e) => {
    e.preventDefault();
    $("#msg").textContent = "確認中…";
    try { if (!(await unlock($("#pw").value, $("#user").value, $("#rem").checked))) $("#msg").textContent = "パスワードが違います。"; }
    catch (err) { bootError(err); }
  };
}

// ---------------------------------------------------------------- progress & sync
function better(a, b) { // a の方が新しい記録か
  if (!a) return false; if (!b) return true;
  return (a.n || 0) > (b.n || 0) || ((a.n || 0) === (b.n || 0) && (a.last || 0) > (b.last || 0));
}
async function pullProgress() {
  const d = await call("GET", "/api/progress");
  S.all = d.users || {}; S.names = d.names || [];
  const mine = S.all[S.user] || {};
  for (const [qid, r] of Object.entries(mine)) if (better(r, S.progress[qid])) S.progress[qid] = r;
  for (const [qid, r] of Object.entries(S.progress)) if (better(r, mine[qid])) S.dirty.add(qid);
  save(progKey(), S.progress);
}
let pushTimer = null;
function schedulePush() { clearTimeout(pushTimer); pushTimer = setTimeout(() => pushProgress(), 4000); }
async function pushProgress(force) {
  if (!S.online || (!S.dirty.size && !force)) return;
  const ids = [...S.dirty];
  if (!ids.length) return;
  const records = Object.fromEntries(ids.map((k) => [k, S.progress[k]]));
  try {
    await call("POST", "/api/progress", { records });
    ids.forEach((k) => S.dirty.delete(k));
    (S.all[S.user] ||= {}); Object.assign(S.all[S.user], records);
  } catch { /* 次回送る */ }
}
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") pushProgress(); });

const seedFor = (u) => !S.index.owner || u === S.index.owner; // xlsx の演習記録はノートの持ち主だけに使う
const progOf = (p, q) => p[q.id] || (q.aka || []).map((a) => p[a]).filter(Boolean).sort((a, b) => (b.last || 0) - (a.last || 0))[0]; // 統合前のIDの記録も引き継ぐ
function rec(q) {
  const r = progOf(S.progress, q);
  if (r) return r;
  if (!seedFor(S.user)) return null;
  if (q.seed === "ok") return { n: 1, ok: 1, ng: 0, box: 2, due: Infinity, res: "ok", seeded: true };
  if (q.seed === "ng") return { n: 1, ok: 0, ng: 1, box: 0, due: 0, res: "ng", seeded: true };
  return null;
}
function status(q, r = rec(q)) {
  if (!r) return "new";
  if (r.res === "ng") return "ng";
  if (r.due <= now()) return "due";
  return "ok";
}
function record(q, correct) {
  const r = { ...(rec(q) || { n: 0, ok: 0, ng: 0, box: 0 }) };
  delete r.seeded;
  r.n++; r.last = now(); r.res = correct ? "ok" : "ng";
  if (correct) { r.ok++; r.box = Math.min((r.box || 0) + 1, INTERVAL_DAYS.length - 1); } else { r.ng++; r.box = 0; }
  r.due = now() + INTERVAL_DAYS[r.box] * 864e5;
  S.progress[q.id] = r; S.dirty.add(q.id);
  save(progKey(), S.progress); schedulePush();
}
function summarize(qs, recOf = rec) {
  qs = qs.filter(ruleOk); // 機械的に作った「見取り図」「検査」の問題を隠している間は、総問題数・進捗にも数えない
  let done = 0, ok = 0, ng = 0, due = 0;
  for (const q of qs) {
    const st = status(q, recOf(q));
    if (st !== "new") done++;
    if (st === "ok") ok++;
    if (st === "ng") ng++;
    if (st === "due" || st === "ng") due++;
  }
  return { total: qs.length, done, ok, ng, due };
}
function bar(s) {
  const w = (x) => (s.total ? (100 * x) / s.total : 0);
  return `<div class="bar"><i class="b-ok" style="width:${w(s.done - s.ng)}%"></i><i class="b-ng" style="width:${w(s.ng)}%"></i></div>`;
}
function statsLine(s) {
  return `<div class="stats"><span>全 <b>${s.total}</b></span><span>解答済 <b>${s.done}</b>（${s.total ? Math.round((100 * s.done) / s.total) : 0}%）</span>
  <span>要復習 <b>${s.ng}</b></span><span>復習期限 <b>${s.due - s.ng}</b></span></div>`;
}

// ---------------------------------------------------------------- overrides / supplements
async function pullOverrides() {
  const d = await call("GET", "/api/overrides");
  for (const o of d.overrides || []) applyOverride(o);
}
function applyOverride(o) {
  const q = S.byId[o.qid];
  if (!q || (o.raw_hash && q.rh && o.raw_hash !== q.rh)) return;
  (S.ovs ||= {})[o.qid] = o.data;
  if (Array.isArray(o.data?.parts)) return splitLocal(q, o.data.parts);
  Object.assign(q, o.data);
  if (q.images?.length && !(q.flags || []).includes("画像")) q.flags = [...(q.flags || []), "画像"];
  const isTf = (q.options || []).length === 2 && q.options.every((x) => ["○", "×"].includes(x.id));
  q.flags = [...new Set([...(q.flags || []).filter((f) => f !== "修正済" && (isTf || f !== "○×")), "修正済"])];
}
function splitLocal(q, parts) { // 1問を複数に分ける（ID は「元のID~1, ~2…」。publish 後も同じ ID になる）
  const list = S.subjects[q.subject]?.questions; if (!list) return;
  const at = list.indexOf(q); if (at < 0) return;
  const kids = parts.map((p, i) => {
    const k = JSON.parse(JSON.stringify(q));
    Object.assign(k, { images: [], ...p, id: q.id + "~" + (i + 1), label: (q.label || "") + `（${i + 1}/${parts.length}）` });
    k.flags = [...new Set([...(k.flags || []).filter((f) => f !== "○×" && f !== "画像"), ...(k.images?.length ? ["画像"] : []), "修正済"])];
    return k;
  });
  list.splice(at, 1, ...kids);
  delete S.byId[q.id]; kids.forEach((k) => { S.byId[k.id] = k; S.orig[k.id] = JSON.parse(JSON.stringify(k)); (S.ovs?.[k.id]) && Object.assign(k, S.ovs[k.id]); });
}
function parseSplit(text) { // 「---」で区切った各ブロック → 問題データ
  return text.split(/^\s*-{3,}\s*$/m).map((b) => b.trim()).filter(Boolean).map((b) => {
    const stem = [], options = [], ex = []; let ans = "", mode = "stem";
    for (const l of b.split("\n")) {
      const a = l.match(/^\s*(?:正解|答え|解答)\s*[:：]\s*(.*)$/), e = l.match(/^\s*解説\s*[:：]\s*(.*)$/);
      const o = l.match(/^\s*([a-zA-Z]|[①-⑳]|[0-9]{1,2}|[○×])\s*[.．:：)）]\s*(.+)$/);
      if (a) { ans = a[1].trim(); mode = "ans"; }
      else if (e) { ex.push(e[1]); mode = "ex"; }
      else if (mode === "ex") ex.push(l);
      else if (o && mode !== "ans") { options.push({ id: o[1], text: o[2].trim(), expl: "" }); mode = "opt"; }
      else if (mode === "opt" && l.trim() && options.length) options[options.length - 1].text += "\n" + l.trim();
      else if (mode === "stem") stem.push(l);
    }
    const written = !options.length;
    return { kind: written ? "written" : "past", stem: stem.join("\n").trim(), options,
      answer: written ? [] : ans.split(/[,、\s]+/).filter(Boolean),
      explanation: written && ans ? `【解答】${ans}\n\n${ex.join("\n").trim()}`.trim() : ex.join("\n").trim() };
  });
}
function openSplit(q, rerender) {
  const block = `${q.stem}\n${q.options.map((o) => `${o.id}. ${o.text}`).join("\n")}\n正解: ${q.answer.join(", ")}\n解説: ${q.explanation || ""}`;
  const d = dialog(`<h3>問題を分割する</h3>
    <p class="small muted">「---」だけの行で区切ると、その数の問題に分かれます。各ブロックは「問題文」「a. 選択肢」（1行に1つ）「正解: a」「解説: …」の順。選択肢がなければ記述問題になり、「正解:」の内容が解答になります。</p>
    <textarea id="sp" rows="18" style="width:100%;font-family:inherit">${esc(block)}\n---\n</textarea>
    <p class="small" id="spv"></p>
    <div class="row" style="margin-top:10px"><button class="primary" id="save">分割して保存（全員に反映）</button><span class="grow"></span><button id="close">閉じる</button></div>
    <p class="small" id="st"></p>`);
  const prev = () => { const ps = parseSplit($("#sp", d).value);
    $("#spv", d).innerHTML = `→ ${ps.length} 問: ` + ps.map((p, i) => `${i + 1}) ${esc(p.stem.slice(0, 20))}… ${p.options.length ? `選択肢${p.options.length}・正解${esc(p.answer.join(",") || "なし")}` : "記述"}`).join("　"); };
  $("#sp", d).oninput = prev; prev();
  $("#close", d).onclick = () => d.close();
  $("#save", d).onclick = async () => {
    const parts = parseSplit($("#sp", d).value);
    if (parts.length < 2) { $("#st", d).textContent = "2問以上に分けてください（「---」の行で区切ります）"; return; }
    const bad = parts.findIndex((p) => !p.stem || (p.options.length && (!p.answer.length || !p.answer.every((a) => p.options.some((o) => o.id === a)))));
    if (bad >= 0) { $("#st", d).textContent = `${bad + 1} 問目: 問題文がないか、正解の記号が選択肢にありません`; return; }
    if (q.images?.length) parts[0].images = q.images; // 図は最初の問題に（あとで各問題の「手で直す」から付け替えられます）
    const data = { parts };
    try {
      await call("POST", "/api/override", { qid: q.id, data, raw_hash: q.rh });
      applyOverride({ qid: q.id, data, raw_hash: q.rh }); d.close(); toast(`${parts.length} 問に分けました`);
      const ss = S.session, at = ss?.qs?.indexOf(q) ?? -1; // 演習中なら、その場で分けた問題に入れ替える
      if (at >= 0) ss.qs.splice(at, 1, ...parts.map((_, i) => S.byId[q.id + "~" + (i + 1)]).filter(Boolean));
      rerender();
    } catch (e) { $("#st", d).textContent = "保存できません: " + e.message; }
  };
}
function revertLocal(qid) { if (S.ovs) delete S.ovs[qid]; if (S.orig[qid]) Object.assign(S.byId[qid], JSON.parse(JSON.stringify(S.orig[qid]))); }
// ---------------------------------------------------------------- 問題を他の科目にも登録（同じ問題・同じ進捗のまま、別の科目にも並ぶ）
async function pullLinks() { S.qlinks = (await call("GET", "/api/qlinks")).links || []; }
function applyLinks() {
  for (const [n, ids] of Object.entries(S.linkAdded || {})) { const b = S.subjects[n]; if (b) b.questions = b.questions.filter((q) => !ids.has(q.id)); }
  S.linkAdded = {};
  for (const l of S.qlinks || []) {
    const q = S.byId[l.qid], b = S.subjects[l.subject];
    if (!q || !b || q.subject === l.subject || b.questions.includes(q)) continue;
    b.questions.push(q); (S.linkAdded[l.subject] ||= new Set()).add(q.id);
  }
}
const linkedTo = (q) => (S.qlinks || []).filter((l) => l.qid === q.id).map((l) => l.subject);
function openLinks(q, rerender) {
  const names = Object.keys(S.subjects).filter((n) => n !== q.subject), on = new Set(linkedTo(q));
  const d = dialog(`<h3>他の科目にも登録</h3>
    <p class="small muted">この問題（${esc(q.subject)}・${esc(q.label || "")}）を、選んだ科目の問題集にも入れます。問題そのもの・進捗・メモは1つのままで共有です（全員に反映）。</p>
    <div class="list" style="max-height:50vh;overflow:auto">${names.map((n) => `<label class="row small" style="gap:6px"><input type="checkbox" value="${esc(n)}" ${on.has(n) ? "checked" : ""}> ${esc(n)}</label>`).join("")}</div>
    <div class="row" style="margin-top:10px"><button class="primary" id="save">保存</button><span class="grow"></span><button id="close">閉じる</button></div><p class="small" id="st"></p>`);
  $("#close", d).onclick = () => d.close();
  $("#save", d).onclick = async () => {
    const want = new Set([...d.querySelectorAll("input[type=checkbox]:checked")].map((x) => x.value));
    try {
      for (const n of names) if (want.has(n) !== on.has(n)) await call("POST", "/api/qlink", { qid: q.id, subject: n, on: want.has(n) });
      S.qlinks = (S.qlinks || []).filter((l) => l.qid !== q.id).concat([...want].map((n) => ({ qid: q.id, subject: n, by: S.user })));
      applyLinks(); d.close(); toast(want.size ? `${[...want].join("、")} にも登録しました` : "他の科目への登録を外しました"); rerender();
    } catch (e) { $("#st", d).textContent = "保存できません: " + e.message; }
  };
}
async function pullPins() { S.pins = {}; for (const x of (await call("GET", "/api/slidepins")).pins || []) S.pins[x.qid] = x; }
async function pullOptPins() { S.optpins = {}; for (const x of (await call("GET", "/api/optpins")).pins || []) S.optpins[x.qid + "|" + x.opt] = x; }
async function replayPath(path) { try { for (const x of await OB.all()) if (x.kind === "api" && x.path.split("?")[0] === path) replayApi(x); } catch {} }
async function pullQa() { S.qa = (await call("GET", "/api/qa")).qa || []; await replayPath("/api/qa"); }
async function pullSups() { S.sups = (await call("GET", "/api/supplements")).supplements || []; await replayPath("/api/supplement"); }
const supsFor = (q) => S.sups.filter((s) => s.qid === q.id);

// ---------------------------------------------------------------- selection
const RULE_KINDS = new Set(["disease", "exam"]); // 見取り図・検査からのルール出題（既定では問題集に入れない。設定で切替）
const ruleOk = (q) => S.settings.ruleQs || !RULE_KINDS.has(q.kind);
const LINK_UNIT = "他科目から"; // 「他の科目にも登録」で入った問題の単元
function pool(subject) {
  const qs = (subject ? S.subjects[subject].questions : Object.values(S.byId)).filter(ruleOk);
  const st = S.settings, key = subject || "*";
  const kinds = st.kinds[key], units = st.units[key], srcs = (st.srcs || {})[key];
  return qs.filter((q) => (!kinds || !kinds.length || kinds.includes(q.kind)) &&
    (!units || !units.length || !subject || units.includes(q.subject !== subject ? LINK_UNIT : q.unit)) &&
    (!srcs || !srcs.length || srcMatch(q, srcs)));
}
// ---- 出典・年度（ほかの分類と違って重なりあり：1問が複数の年度・出典にまたがる／年度のない問題もある）
const SRC_TYPES = ["本試", "追試", "再試", "前期", "後期", "学習目標", "国試", "CBT", "講義"];
function srcTags(q) { // → [{t: 出典の種類, y: 年度, sim: 類題として書かれた年度か}]
  if (q._src && q._srcV === q.source) return q._src;
  let src = String(q.source || q.label || "").normalize("NFKC");
  const out = [], seen = new Set();
  const typeOf = (x) => { const p = x.match(/^\s*\d{2}\s*(前|後)/); if (p) return p[1] + "期";
    return SRC_TYPES.find((t) => x.includes(t)) || (/国家試験|^\s*\d{3}[A-F]\d/.test(x) ? "国試" : /スライド/.test(x) ? "講義" : ""); };
  const yearOf = (x) => { const m = x.match(/(?:19|20)\d\d/); if (m) return m[0]; const p = x.match(/^\s*(\d{2})\s*[前後]/); if (p) return "20" + p[1];
    const k = x.match(/国試\s*(\d{3})/); if (k) return String(+k[1] + 1906); const r = x.match(/(?:令和|R)\s*(\d{1,2})/); return r ? String(2018 + +r[1]) : ""; };
  const add = (t, y, sim) => { if (t === "CBT") return; /* 暫定: CBTは年度を拾い違えるため除外 */ if (!y && !t) return; const k = t + "|" + y; if (seen.has(k)) { if (!sim) out.find((o) => o.t + "|" + o.y === k).sim = false; return; } seen.add(k); out.push({ t, y, sim }); };
  const sims = [];
  src = src.replace(/[（(]\s*類題\s*[:：]([^）)]*)[）)]/g, (_, x) => { sims.push(x); return ""; })
    .replace(/[（(]\s*類題\s*[）)]/g, "〈類題〉")              // 「2025学習目標（…）②（類題）」＝その出典は類題
    .replace(/[（(][^（）()]*[）)]/g, "")                         // ほかのかっこ書き（担当・1/15 など）は年度の判定に使わない
    .replace(/((?:19|20)\d\d)\/(\d{1,2})\/(\d{1,2})/g, "$1年$2月$3日");
  let main = "";
  for (const part of src.split(/[／\/]/).map((x) => x.trim()).filter(Boolean)) { const t = typeOf(part), y = yearOf(part); if (y) { add(t, y, part.includes("〈類題〉")); main ||= t; } }
  for (const s of sims) for (const part of s.split(/[／\/、,]/)) { const y = yearOf(part); if (y) add(typeOf(part) || main, y, true); }
  q._srcV = q.source; return (q._src = out);
}
const srcKey = (o) => `${o.t}|${o.y}`;
function srcMatch(q, sel) {
  const tags = srcTags(q).filter((o) => S.settings.srcSim || !o.sim);
  if (!tags.length) return sel.includes("none");
  return tags.some((o) => sel.includes(srcKey(o)));
}
function srcPanel(name, b) { // 科目ページ：出典×年度の表。マスを押すと選ぶ（複数可・どれかに当たる問題）
  const key = name, sel = (S.settings.srcs ||= {})[key] || [];
  const qs = b.questions.filter(ruleOk), cnt = new Map(); let none = 0;
  for (const q of qs) { const t = srcTags(q).filter((o) => S.settings.srcSim || !o.sim); if (!t.length) none++; for (const o of t) cnt.set(srcKey(o), (cnt.get(srcKey(o)) || 0) + 1); }
  if (!cnt.size) return "";
  const keys = [...cnt.keys()].map((k) => k.split("|"));
  const years = [...new Set(keys.map(([, y]) => y))].sort();
  const types = [...new Set(keys.map(([t]) => t))].sort((a, c) => (SRC_TYPES.indexOf(a) + 1 || 99) - (SRC_TYPES.indexOf(c) + 1 || 99));
  const sim = qs.some((q) => srcTags(q).some((o) => o.sim));
  return `<label class="field">出典・年度 <span class="small muted">（未選択＝すべて。1問が複数の年度にまたがることがあります。選んだマスのどれかに当たる問題が出ます）</span></label>
    <div class="srcmat-wrap"><table class="srcmat"><tr><th></th>${years.map((y) => `<th><button class="ghost small" data-sy="${y}" title="${y}年度をまとめて選ぶ">${y}</button></th>`).join("")}</tr>
    ${types.map((t) => `<tr><th><button class="ghost small" data-st="${esc(t)}" title="この出典をまとめて選ぶ">${esc(t || "出典不明")}</button></th>${years.map((y) => { const k = `${t}|${y}`, n = cnt.get(k);
      return `<td>${n ? `<button class="chip small ${sel.includes(k) ? "on" : ""}" data-sk="${esc(k)}">${n}</button>` : ""}</td>`; }).join("")}</tr>`).join("")}</table></div>
    <div class="row" style="gap:8px;margin-top:4px;flex-wrap:wrap">${none ? `<button class="chip small ${sel.includes("none") ? "on" : ""}" data-sk="none" title="オリジナル問題など、年度の書かれていない問題">年度なし（${none}）</button>` : ""}
      ${sim ? `<label class="small"><input type="checkbox" id="srcsim" ${S.settings.srcSim ? "checked" : ""}> 「類題」として書かれた年度も含める</label>` : ""}
      ${sel.length ? `<button class="ghost small" id="srcclr">選択を外す</button>` : ""}</div>`;
}
function bindSrcPanel(name) {
  const key = name, st = S.settings; st.srcs ||= {};
  const set = (keys, on) => { const a = new Set(st.srcs[key] || []); keys.forEach((k) => (on ? a.add(k) : a.delete(k))); st.srcs[key] = [...a]; save(LS.set, st); renderSubject(name); };
  const all = [...app().querySelectorAll("[data-sk]")].map((b) => b.dataset.sk);
  app().querySelectorAll("[data-sk]").forEach((b) => (b.onclick = () => set([b.dataset.sk], !b.classList.contains("on"))));
  const group = (pred) => { const ks = all.filter((k) => k !== "none" && pred(k.split("|"))); const on = ks.some((k) => !(st.srcs[key] || []).includes(k)); set(ks, on); };
  app().querySelectorAll("[data-sy]").forEach((b) => (b.onclick = () => group(([, y]) => y === b.dataset.sy)));
  app().querySelectorAll("[data-st]").forEach((b) => (b.onclick = () => group(([t]) => t === b.dataset.st)));
  $("#srcsim") && ($("#srcsim").onchange = (e) => { st.srcSim = e.target.checked; save(LS.set, st); renderSubject(name); });
  $("#srcclr") && ($("#srcclr").onclick = () => { st.srcs[key] = []; save(LS.set, st); renderSubject(name); });
}
function mixOptions() {
  const cur = Math.round(Number(S.settings.newPct ?? 70) / 10) * 10;
  return [100, 90, 80, 70, 60, 50, 40, 30, 20, 10, 0].map((v) => `<option value="${v}" ${v === cur ? "selected" : ""}>${v / 10}：${(100 - v) / 10}${v === 70 ? "（標準）" : ""}</option>`).join("");
}
const everNg = (q) => (rec(q)?.ng || 0) > 0;
function pick(qs, n, mode) {
  if (mode === "wrongever") { // 一度でも間違えたことのある問題だけ（いま正解できていても対象）。直近の誤答・期限の近いものを優先
    return shuffle(qs.filter(everNg)).sort((a, b) => (status(a) === "ng" ? 0 : 1) - (status(b) === "ng" ? 0 : 1)).slice(0, n);
  }
  if (mode === "review") {
    return qs.filter((q) => ["ng", "due"].includes(status(q)))
      .sort((a, b) => (rec(a).box - rec(b).box) || (rec(a).due - rec(b).due)).slice(0, n);
  }
  // 未着手（新出）と復習の割合。既定は 新出7：復習3。足りない方は、もう一方で補う
  const pct = Math.min(100, Math.max(0, Number(S.settings.newPct ?? 70)));
  const due = shuffle(qs.filter((q) => ["ng", "due"].includes(status(q))));
  const byUnit = {};
  for (const q of qs) if (status(q) === "new") (byUnit[q.subject + "/" + q.unit] ||= []).push(q);
  const cover = (k) => { const s = summarize(qs.filter((q) => q.subject + "/" + q.unit === k)); return s.done / s.total; };
  const keys = Object.keys(byUnit).sort((a, b) => cover(a) - cover(b) || Math.random() - 0.5);
  for (const k of keys) shuffle(byUnit[k]);
  const out = [];
  const takeNew = (m) => {   // 理解の進んでいない単元から順に、1問ずつ
    let got = 0;
    while (got < m && keys.some((k) => byUnit[k].length)) {
      for (const k of keys) { if (got >= m) break; const q = byUnit[k].shift(); if (q) { out.push(q); got++; } }
    }
    return got;
  };
  const wantNew = Math.round((n * pct) / 100);
  const gotNew = takeNew(wantNew);
  out.push(...due.splice(0, n - wantNew + (wantNew - gotNew)));
  if (out.length < n) takeNew(n - out.length);
  if (out.length < n) {
    const rest = qs.filter((q) => !out.includes(q)).sort((a, b) => (rec(a)?.box ?? 0) - (rec(b)?.box ?? 0));
    out.push(...rest.slice(0, n - out.length));
  }
  return shuffle(out);
}

// ---------------------------------------------------------------- views
function setTitle(t) { $("#title").textContent = t; document.title = t === siteTitle() ? t : t + " | " + siteTitle(); }
// ほかのサイト（同じ仕組みで中身が違うもの）への行き来。docs/sites.json は publish が書く（ほかにサイトがなければ無い）
async function loadSites() {
  let own;
  try { const r = await fetch("sites.json", { cache: "no-store" }); if (!r.ok) return; own = await r.json(); } catch { return; }
  // 一覧は各サイトを publish したときの控えなので、後から増えたサイトが載っていないことがある。
  // ほかのサイトの一覧も読んで合わせる（どれか1つが新しければ、全部のサイトに出る）
  const all = new Map(own.map((x) => [x.name, { ...x }]));
  const okUrl = (u) => /^https?:\/\//.test(String(u || ""));   // URL でないもの（gh のエラーの文字など）は使わない
  for (const e of all.values()) if (!okUrl(e.url)) e.url = "";
  const lists = await Promise.all([...all.values()].filter((x) => x.url && !x.me).map(async (x) => {
    try { const r = await fetch(new URL("sites.json", x.url.endsWith("/") ? x.url : x.url + "/"), { cache: "no-store" }); return r.ok ? await r.json() : []; }
    catch { return []; }
  }));
  for (const l of lists) for (const x of Array.isArray(l) ? l : []) {
    const e = all.get(x.name);
    if (!x || !x.name) continue;
    const u = okUrl(x.url) ? x.url : "";
    if (!e) all.set(x.name, { name: x.name, title: x.title, url: u, me: false });
    else { if (!e.url && u) e.url = u; if (!e.title && x.title) e.title = x.title; }
  }
  S.sites = [...all.values()].filter((x) => x.url || x.me).sort((a, b) => (a.name !== "main") - (b.name !== "main") || a.name.localeCompare(b.name));
  if (!S.sites || S.sites.length < 2) return;
  const nav = document.createElement("select"); nav.id = "sitesel"; nav.title = "ほかのサイトへ";
  nav.innerHTML = S.sites.map((x) => `<option value="${esc(x.url)}" ${x.me ? "selected" : ""}>${esc(x.title)}</option>`).join("");
  nav.onchange = () => { const u = nav.value; if (u) location.href = u; };
  $("#title").after(nav);
}

function renderHome() {
  S.view = "home"; setTitle(siteTitle());
  const sAll = summarize(Object.values(S.byId));
  let html = `<div class="card"><div class="row"><div class="grow"><b>${esc(S.user)}</b> さん ${S.api ? (S.online ? '<span class="tag">同期中</span>' : '<span class="tag warn">オフライン</span>') : ""}
    ${statsLine(sAll)}
    <div class="small muted">内訳: ${S.index.subjects.map((x) => { const t = summarize(S.subjects[x.name].questions); return `${esc(x.name)} ${t.done}/${t.total}`; }).join("　")}</div></div></div>${bar(sAll)}
    <div class="row" style="margin-top:12px">
      <button class="primary" data-go="quiz" data-s="">全科目から ${S.settings.n} 問</button>
      <button data-go="review" data-s="" ${sAll.due ? "" : "disabled"}>復習（${sAll.due}）</button>
      ${S.online ? `<button id="everyone">みんなの進捗</button><button id="addd">＋ データを追加</button>` : ""}</div></div>`;
  for (const s of S.index.subjects) {
    const sum = summarize(S.subjects[s.name].questions);
    html += `<button class="card subject" data-subj="${esc(s.name)}"><h3>${esc(s.name)}</h3>${bar(sum)}${statsLine(sum)}</button>`;
  }
  html += `<p class="small muted center">データ更新: ${esc(S.index.built)}</p>`;
  app().innerHTML = html;
  app().querySelectorAll("[data-subj]").forEach((b) => (b.onclick = () => renderSubject(b.dataset.subj)));
  $("#everyone") && ($("#everyone").onclick = renderEveryone);
  $("#addd") && ($("#addd").onclick = () => renderAdd(""));
  bindGo();
}

function bindGo() {
  app().querySelectorAll("[data-go]").forEach((b) => (b.onclick = () => {
    const subj = b.dataset.s || null, go = b.dataset.go, qs = pool(subj);
    if (go === "quiz") startQuiz(pick(qs, S.settings.n, "normal"), subj);
    if (go === "review") startQuiz(pick(qs, S.settings.n, "review"), subj);
    if (go === "wrongever") startQuiz(pick(qs, S.settings.n, "wrongever"), subj);
    if (go === "cards") startCards(pick(qs, Math.max(S.settings.n, 10), "normal"), subj);
    if (go === "cards-review") startCards(pick(qs, 30, "review"), subj);
    if (go === "ask") renderAskPage(subj);
  }));
}

function renderSubject(name) {
  S.view = "subject"; setTitle(name);
  const b = S.subjects[name], key = name;
  const kinds = [...new Set(b.questions.filter(ruleOk).map((q) => q.kind))];
  const selK = S.settings.kinds[key] || [], selU = S.settings.units[key] || [];
  const sp = summarize(pool(name)), spAll = summarize(b.questions), nEver = pool(name).filter(everNg).length;
  const nLink = b.questions.filter((q) => q.subject !== name).length;
  const units = nLink ? [...b.units, { id: LINK_UNIT, title: `他の科目から登録した問題（${nLink}）` }] : b.units;
  const unitRows = units.map((u) => {
    const s = summarize(b.questions.filter((q) => (q.subject !== name ? LINK_UNIT : q.unit) === u.id));
    return `<tr class="urow" data-ur="${esc(u.id)}" title="押すと、この単元の問題を1問ずつ選べます"><td>${esc(u.id)}</td><td>${esc(u.title)}</td><td class="num">${s.done}/${s.total}</td>
      <td class="num">${s.done ? Math.round((100 * (s.done - s.ng)) / s.done) : "-"}%</td><td class="num">${s.ng || ""}</td></tr>`;
  }).join("");
  const subjSups = S.sups.filter((x) => x.subject === name && !x.qid);
  app().innerHTML = `
  <div class="card">
    <label class="field">種別（未選択＝すべて）</label>
    <div class="chips">${kinds.map((k) => `<button class="chip ${selK.includes(k) ? "on" : ""}" data-k="${k}">${KIND[k] || k}（${b.questions.filter((q) => q.kind === k).length}）</button>`).join("")}</div>
    <label class="field">単元（未選択＝すべて）</label>
    <div class="chips">${units.map((u) => `<button class="chip ${selU.includes(u.id) ? "on" : ""}" data-u="${esc(u.id)}" title="${esc(u.title)}">${esc(u.id)}</button>`).join("")}</div>
    ${srcPanel(name, b)}
    <label class="field">1回の問題数</label>
    <select id="n">${[3, 5, 10, 20].map((x) => `<option ${x === S.settings.n ? "selected" : ""}>${x}</option>`).join("")}</select>
    <label class="field">出題の割合（未着手：復習）</label>
    <select id="npct">${mixOptions()}</select>
    <div style="margin-top:14px">${bar(spAll)}${statsLine(spAll)}
      ${sp.total !== spAll.total ? `<div class="small muted">いまの絞り込み（種別・単元・出典）では ${sp.total} 問中 ${sp.done} 問が解答済みで、演習・復習はこの範囲から出ます。</div>` : ""}</div>
    <div class="row" style="margin-top:12px">
      <button class="primary" data-go="quiz" data-s="${esc(name)}">演習スタート</button>
      <button data-go="review" data-s="${esc(name)}" ${sp.due ? "" : "disabled"}>復習（${sp.due}）</button>
      <button data-go="wrongever" data-s="${esc(name)}" ${nEver ? "" : "disabled"} title="一度でも間違えたことのある問題だけを出題">誤答のみ（${nEver}）</button>
      <button data-go="cards" data-s="${esc(name)}">フラッシュカード</button>
      <button data-go="cards-review" data-s="${esc(name)}" ${sp.due ? "" : "disabled"}>復習カード</button>
      ${S.online ? `<button data-go="ask" data-s="${esc(name)}">AIに質問</button><button class="ghost" id="addd">＋ データを追加</button>` : ""}
    </div>
  </div>
  <div class="card"><b>単元ごとの進捗</b> <span class="small muted">（行を押すと問題を選べます）</span>
    <table><tr><th>単元</th><th>タイトル</th><th class="num">解答済</th><th class="num">正答率</th><th class="num">要復習</th></tr>${unitRows}</table></div>
  ${S.online && (b.slides || []).length ? `<div class="card"><b>講義スライド</b> <span class="small muted">（画面の下に開きます）</span>
    <div class="slist">${[...b.slides].sort((x, y) => unitKey(x.lec) - unitKey(y.lec) || x.name.localeCompare(y.name)).map((f) =>
      `<button class="ghost small" data-slf="${f.id}"><span class="tag">${esc(f.lec || "？")}</span> ${esc(f.name)} <span class="muted">${f.pages}p</span></button>`).join("")}</div></div>` : ""}
  ${S.online ? resGroups().filter((g) => g.key !== "slides" && slideFiles(name, g.key).length).map((g) => `<div class="card"><b>📚 ${esc(g.name)}</b>
    <div class="slist">${[...slideFiles(name, g.key)].sort((x, y) => x.path.localeCompare(y.path)).map((f) =>
      `<button class="ghost small" data-slf="${f.id}">${esc(f.name)} <span class="muted">${f.pages}p</span></button>`).join("")}</div></div>`).join("") : ""}
  ${S.online ? `<div class="card" id="memolog"></div><div class="card" id="qalog"></div>` : ""}
  ${subjSups.length ? `<div class="card"><b>AI補足（科目全体）</b>${subjSups.map(supHtml).join("")}</div>` : ""}`;
  const toggle = (obj, val) => { const a = obj[key] || (obj[key] = []); const i = a.indexOf(val); i < 0 ? a.push(val) : a.splice(i, 1); save(LS.set, S.settings); renderSubject(name); };
  app().querySelectorAll("[data-k]").forEach((x) => (x.onclick = () => toggle(S.settings.kinds, x.dataset.k)));
  app().querySelectorAll("[data-u]").forEach((x) => (x.onclick = () => toggle(S.settings.units, x.dataset.u)));
  app().querySelectorAll("[data-ur]").forEach((tr) => (tr.onclick = () => openUnitPicker(name, tr.dataset.ur)));
  bindSrcPanel(name);
  $("#n").onchange = (e) => { S.settings.n = +e.target.value; save(LS.set, S.settings); };
  $("#npct").onchange = (e) => { S.settings.newPct = +e.target.value; save(LS.set, S.settings); };
  bindSupDelete(() => renderSubject(name));
  if (S.online) { drawMemoLog(name, ""); drawQaLog(name, ""); pullQa().then(() => { if (S.view === "subject" && $("#qalog")) drawQaLog(name, $("#qaf")?.value || ""); }).catch(() => {});
    pullMemoPosts().then(() => { if (S.view === "subject" && $("#memolog")) drawMemoLog(name, $("#mlf")?.value || ""); }).catch(() => {}); }
  app().querySelectorAll("[data-slf]").forEach((x) => (x.onclick = () => { SV.g = fileInfo(x.dataset.slf)?.g || "slides"; openSlides(name, null, false, x.dataset.slf); }));
  $("#addd") && ($("#addd").onclick = () => renderAdd(name));
  bindGo();
}
function drawMemoLog(name, filter) { // 科目ページのメモ一覧（自分／みんな）。各メモから元の問題へ飛べる
  const box = $("#memolog"); if (!box) return;
  const tab = S.memoTab || "mine", f = filter.trim().toLowerCase();
  const inSubj = (S.mposts || []).filter((m) => m.subject === name);
  const mine = inSubj.filter((m) => m.mine), shared = inSubj.filter((m) => !m.mine);
  const base = (tab === "mine" ? mine : shared).slice().sort((a, b) => (b.updated || b.at) - (a.updated || a.at));
  const list = f ? base.filter((m) => ((m.title || "") + (m.body || "") + (S.byId[m.qid]?.label || "") + (m.refs || []).map((r) => r.title || "").join(" ")).toLowerCase().includes(f)) : base;
  const dt = (t) => new Date(t).toLocaleDateString("ja-JP", { month: "numeric", day: "numeric" });
  box.innerHTML = `<b>メモ一覧</b>
    <div class="row" style="margin:6px 0;gap:6px;flex-wrap:wrap">
      <button class="chip small ${tab === "mine" ? "on" : ""}" data-mltab="mine">自分のメモ ${mine.length}</button>
      <button class="chip small ${tab === "all" ? "on" : ""}" data-mltab="all">みんなのメモ ${shared.length}</button></div>
    ${base.length ? `<input id="mlf" placeholder="メモを検索" value="${esc(filter)}" style="margin:4px 0 8px">` : `<p class="small muted">まだありません。問題の解説画面やスライドの「📝 メモに追加」から書けます。</p>`}
    ${list.map((m) => `<details class="qa memo-post"><summary><span class="muted small">${dt(m.updated || m.at)}${S.byId[m.qid]?.label ? " ・" + esc(S.byId[m.qid].label) : ""}</span>
      ${tab === "mine" ? (m.shared ? `<span class="tag">共有中</span>` : `<span class="tag gray">自分だけ</span>`) : ""} ${esc(memoTitle(m))}</summary>
      <div class="pre md" style="margin-top:6px">${md(m.body || "")}</div>
      ${memoImgsHtml(m.refs)}${linkCardsHtml(m.refs, "view")}
      ${(m.refs || []).filter((r) => !isCardRef(r)).length ? `<div class="mrefs">${m.refs.map((r, i) => isCardRef(r) ? "" : `<button class="chip small" data-mlref="${m.id}:${i}">${refIcon(r)} ${esc(r.title || r.t)}</button>`).join("")}</div>` : ""}
      <div class="row end">${S.byId[m.qid] ? `<button class="ghost small" data-qaopen="${esc(m.qid)}">この問題を開く ›</button>` : `<span class="small muted">（問題が見つかりません）</span>`}</div></details>`).join("")}`;
  box.querySelectorAll("[data-mltab]").forEach((b) => (b.onclick = () => { S.memoTab = b.dataset.mltab; drawMemoLog(name, ""); }));
  const mf = $("#mlf", box);
  if (mf) mf.oninput = () => { const pos = mf.selectionStart; drawMemoLog(name, mf.value); const n = $("#mlf"); n.focus(); n.setSelectionRange(pos, pos); };
  hydrateImgs(box);
  box.querySelectorAll("[data-mlref]").forEach((b) => (b.onclick = () => { const [id, i] = b.dataset.mlref.split(":"); const m = S.mposts.find((x) => x.id === +id); showRef(m?.refs[+i], S.byId[m.qid]); }));
  box.querySelectorAll("[data-qaopen]").forEach((b) => (b.onclick = () => openQuestion(b.dataset.qaopen)));
}
function drawQaLog(name, filter) {
  const box = $("#qalog"); if (!box) return;
  const tab = S.qaTab || "mine", arch = !!S.qaArch;
  const inSubj = S.qa.filter((x) => x.subject === name);
  const mine = inSubj.filter((x) => x.mine), shared = inSubj.filter((x) => !x.mine || x.shared);
  const base = tab === "mine" ? mine.filter((x) => arch || !x.archived) : shared;
  const f = filter.trim().toLowerCase();
  const list = f ? base.filter((x) => (x.question + x.answer + (x.label || "")).toLowerCase().includes(f)) : base;
  const d = (t) => new Date(t).toLocaleDateString("ja-JP", { month: "numeric", day: "numeric" });
  const nArch = mine.filter((x) => x.archived).length;
  box.innerHTML = `<b>AIへの質問</b>
    <div class="row" style="margin:6px 0;gap:6px;flex-wrap:wrap">
      <button class="chip small ${tab === "mine" ? "on" : ""}" data-qatab="mine">自分の質問 ${mine.filter((x) => !x.archived).length}</button>
      <button class="chip small ${tab === "all" ? "on" : ""}" data-qatab="all">みんなの質問 ${shared.length}</button>
      ${tab === "mine" && nArch ? `<label class="small muted"><input type="checkbox" id="qaarch" ${arch ? "checked" : ""}> アーカイブも表示（${nArch}）</label>` : ""}</div>
    <p class="small muted">${tab === "mine" ? "自分の質問は、ふだん匿名でみんなに共有されます。共有をやめたいものは「共有解除」できます。" : "共有された質問です。誰の質問かは表示されません。"}</p>
    ${base.length ? `<input id="qaf" placeholder="質問を検索" value="${esc(filter)}" style="margin:4px 0 8px">` : `<p class="small muted">まだありません。問題の解説画面や「AIに質問」から質問すると、ここに残ります。</p>`}
    ${list.map((x) => qaCardHtml(x, tab)).join("")}`;
  const redraw = () => drawQaLog(name, $("#qaf", box)?.value ?? filter);
  box.querySelectorAll("[data-qatab]").forEach((b) => (b.onclick = () => { S.qaTab = b.dataset.qatab; drawQaLog(name, ""); }));
  const ca = $("#qaarch", box); if (ca) ca.onchange = () => { S.qaArch = ca.checked; redraw(); };
  const qaf = $("#qaf", box);
  if (qaf) qaf.oninput = () => { const pos = qaf.selectionStart; drawQaLog(name, qaf.value); const n = $("#qaf"); n.focus(); n.setSelectionRange(pos, pos); };
  bindQaCards(box, redraw);
}

// ---------------------------------------------------------------- 追加データ（誰でも追加できる）
async function pullContrib() {
  const d = await call("GET", "/api/contrib");
  S.contrib = d.items || []; S.contribOwner = d.owner || "";
  S.removed = new Set(S.contrib.filter((c) => c.status === "removed").map((c) => c.id));
}
function applyRemoved() { // 取り除いたデータ群だけから来た問題は、次の更新を待たずに隠す
  if (!S.removed.size) return;
  for (const b of Object.values(S.subjects)) {
    b.questions = b.questions.filter((q) => {
      const gone = q.bt && q.bt.every((x) => S.removed.has(x));
      if (gone) delete S.byId[q.id];
      return !gone;
    });
  }
  S.index.subjects = S.index.subjects.filter((s) => S.subjects[s.name].questions.length);
}
const C_STATUS = { uploading: "送信途中", pending: "取り込み待ち（次のデータ更新で反映）", active: "反映済み", failed: "取り込めませんでした", removed: "取り除き済み" };
function contribLine(c) {
  const d = new Date(c.at).toLocaleString("ja-JP", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const st = c.status === "active" ? `反映済み ${c.n_q}問（新規 ${c.n_new}・既存と統合 ${c.n_merged}）` : C_STATUS[c.status] || c.status;
  return `<div class="crow"><div><b>${esc(c.subject)}</b> <span class="small muted">${d}・${esc(c.user)}</span>
    ${c.subject !== c.orig_subject ? `<span class="small muted">（${esc(c.orig_subject)} から移動）</span>` : ""}</div>
    <div class="small">${c.files.map((f) => esc(f.name)).join("、")}</div>
    <div class="small ${c.status === "failed" ? "ng-t" : c.status === "active" ? "ok-t" : "muted"}">${esc(st)}</div>
    ${c.msg && c.status !== "removed" ? `<div class="small muted pre">${esc(c.msg)}</div>` : ""}
    ${c.status === "failed" && (c.can || c.mine) ? `<button class="small" data-ca="retry" data-id="${c.id}" style="margin-top:4px">再取り込み</button>
      <span class="small muted">（次のデータ更新でもう一度読み取ります）</span>` : ""}</div>`;
}
function renderAdd(subject) {
  S.view = "add"; setTitle("データを追加");
  if (!S.online) { app().innerHTML = `<div class="card">データの追加には同期サーバーへの接続が必要です。</div>`; return; }
  const names = (S.allSubjects || S.index.subjects).map((x) => x.name);
  const mine = S.contrib.filter((c) => c.mine);
  app().innerHTML = `<div class="card"><b>データを追加</b>
    <p class="small muted">学習ノート（xlsx）や、試験問題の PDF（問題冊子・別冊・正答表をまとめて）を送ると、次のデータ更新のときに問題として取り込まれます。
    すでにある問題と同じものは自動でまとめられ、解説はユーザーごとに残ります（設定で表示方法を選べます）。</p>
    <label class="field">入れる分野</label>
    <select id="cs">${names.map((n) => `<option ${n === subject ? "selected" : ""}>${esc(n)}</option>`).join("")}<option value="__new">＋ 新しい分野…</option></select>
    <input id="csn" placeholder="新しい分野の名前（例: 病理学）" hidden style="margin-top:6px">
    <label class="field">ファイル（xlsx / pdf / docx / pptx / csv。1つ 300MB まで・複数可）</label>
    <input type="file" id="cf" multiple accept=".xlsx,.xlsm,.csv,.pdf,.docx,.pptx">
    <p class="small muted">問題として読めたPDFは、取り込み後にサイト側の保存から消えます（容量節約。publish したPCの contrib/ には残ります）。それ以外の資料は参考資料としてスライド欄・メモの参照に出ます。</p>
    <label class="field">メモ（任意）</label><input id="cn" placeholder="例: 2025年度 後期の過去問">
    <div class="row" style="margin-top:12px"><button class="primary" id="cup">送信</button><span id="cst" class="small muted"></span></div></div>
    <div class="card"><b>あなたが追加したデータ</b>${mine.length ? mine.map(contribLine).join("") : `<p class="small muted">まだありません。</p>`}</div>`;
  bindAdvanced(() => renderAdd(subject));
  const sel = $("#cs");
  sel.onchange = () => { $("#csn").hidden = sel.value !== "__new"; };
  if (!names.length) { sel.value = "__new"; $("#csn").hidden = false; }
  $("#cup").onclick = async () => {
    const subj = (sel.value === "__new" ? $("#csn").value : sel.value).trim();
    const files = [...$("#cf").files];
    const st = $("#cst");
    if (!subj) return toast("分野を選んでください");
    if (!files.length) return toast("ファイルを選んでください");
    const MAXF = 300 * 1048576, CH = 20 * 1048576;
    const big = files.find((f) => f.size > MAXF);
    if (big) return toast(`${big.name} は 300MB を超えています`);
    $("#cup").disabled = true;
    let id = null;
    try {
      st.textContent = "準備中…";
      id = (await call("POST", "/api/contrib", { subject: subj, note: $("#cn").value, files: files.map((f) => ({ name: f.name, size: f.size })) })).id;
      for (let i = 0; i < files.length; i++) {
        const parts = Math.max(1, Math.ceil(files[i].size / CH));
        for (let k = 0; k < parts; k++) { // 20MB ずつ送る
          st.textContent = `送信中 ${i + 1}/${files.length}: ${files[i].name}${parts > 1 ? `（${k + 1}/${parts}）` : ""}`;
          const r = await fetch(`${S.api}/api/contrib/${id}/${i}${parts > 1 ? "/" + k + "?parts=" + parts : ""}`, { method: "PUT", body: files[i].slice(k * CH, (k + 1) * CH),
            headers: { "x-access": S.access, "x-user": encodeURIComponent(S.user), "x-pin": S.pin || "", "content-type": "application/octet-stream" } });
          if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`);
        }
      }
      await call("POST", `/api/contrib/${id}/submit`);
      await pullContrib();
      toast("送信しました。次のデータ更新で取り込まれます");
      renderAdd(subj);
    } catch (e) {
      st.textContent = "送信できませんでした: " + e.message;
      if (id) call("POST", `/api/contrib/${id}/action`, { action: "cancel" }).catch(() => {});
      $("#cup").disabled = false;
    }
  };
}
function advancedHtml() { // 設定画面の奥：データ群の取り除き・移動（めったに使わない）
  const items = S.contrib.filter((c) => c.status !== "uploading" || c.mine);
  return `<details class="adv"><summary class="small muted">データの管理（上級者向け・ふだんは使いません）</summary>
    <p class="small muted">追加したデータを丸ごと取り除いたり、別の分野へ移したりできます。操作できるのは、追加した本人とノートの持ち主だけです。
    取り除いた問題はすぐ見えなくなり、移動は次のデータ更新で反映されます。</p>
    ${items.length ? items.map((c) => `<div class="advrow">${contribLine(c)}${c.can ? `<div class="row" style="gap:6px">
      ${c.status === "removed" ? `<button class="small" data-ca="restore" data-id="${c.id}">元に戻す</button>`
        : ["pending", "uploading", "failed"].includes(c.status) ? `<button class="small" data-ca="cancel" data-id="${c.id}">取り消す</button>`
        : `<button class="small" data-ca="remove" data-id="${c.id}">取り除く</button>`}
      <button class="small" data-ca="move" data-id="${c.id}">別の分野へ移動</button></div>` : ""}</div>`).join("") : `<p class="small muted">追加されたデータはありません。</p>`}
    ${S.contribOwner && S.contribOwner === S.user ? `<div id="watchbox"></div>` : ""}
  </details>`;
}
function bindAdvanced(rerender) {
  app().querySelectorAll("[data-ca]").forEach((b) => (b.onclick = async () => {
    const c = S.contrib.find((x) => x.id === b.dataset.id), a = b.dataset.ca;
    const body = { action: a };
    if (a === "move") {
      const to = prompt(`「${c.subject}」に入れたこのデータを、どの分野へ移しますか？（分野名を入力）`, c.subject);
      if (!to || to.trim() === c.subject) return;
      body.subject = to.trim();
    } else if (a !== "retry" && !confirm({ remove: "このデータ群から来た問題・解説をまとめて取り除きます。よろしいですか？（あとで元に戻せます）",
      restore: "取り除いたデータを元に戻します（次のデータ更新で反映）。", cancel: "この追加を取り消します（ファイルも削除されます）。" }[a])) return;
    try {
      await call("POST", `/api/contrib/${c.id}/action`, body);
      await pullContrib(); applyRemoved();
      toast({ retry: "再取り込みを予約しました（次のデータ更新で読み取ります）", remove: "取り除きました", restore: "元に戻しました（次のデータ更新で反映）", cancel: "取り消しました", move: "移動しました（次のデータ更新で反映）" }[a]);
      rerender();
    } catch (e) { toast("できませんでした: " + e.message); }
  }));
}


// ---------------------------------------------------------------- スプレッドシート監視（ノートの持ち主だけ。設定画面の奥）
async function renderWatch() {
  const box = $("#watchbox");
  if (!box) return;
  let d;
  try { d = await call("GET", "/api/watch"); } catch (e) { box.innerHTML = `<p class="small muted">読み込めませんでした: ${esc(e.message)}</p>`; return; }
  if (!d.can) { box.innerHTML = ""; return; }
  S._wopen = S._wopen || new Set();     // 開いている大分野（小分野は開いたときだけ表示）
  const cfg = S._watch = S._watch || { sheets: d.cfg.sheets || [], map: { ...(d.cfg.map || {}) }, dflt: d.cfg.dflt || "CBT", dflt_kokushi: d.cfg.dflt_kokushi || "国試" };
  const found = d.found || {};
  const names = [...new Set([...(S.allSubjects || S.index.subjects).map((x) => x.name), ...Object.values(cfg.map), cfg.dflt, cfg.dflt_kokushi, "国試"].filter(Boolean))];
  const keys = [...new Set([...Object.keys(found), ...Object.keys(cfg.map)])].sort();
  // 一番上は「CBT」「国試」。その下に大分野、さらに小分野（国試の分野は「国試/大分野/小分野」で CBT と別に対応付ける）
  const kinds = [["CBT", keys.filter((k) => !k.startsWith("国試/")), "", "__dflt", cfg.dflt],
                 ["国試", keys.filter((k) => k.startsWith("国試/")), "国試/", "__dfltk", cfg.dflt_kokushi]];
  const opt = (cur, blank) => `${blank ? `<option value="">${blank}</option>` : ""}${names.map((n) => `<option ${n === cur ? "selected" : ""}>${esc(n)}</option>`).join("")}<option value="__new">＋ 新しい分野…</option>`;
  const row = (k, label, indent, cnt = found[k]) => `<div class="erow" style="${indent ? "padding-left:14px" : ""}"><span class="grow small">${esc(label)}${cnt ? ` <span class="muted">（${cnt}問）</span>` : ""}</span>
    <select data-wm="${esc(k)}">${opt(cfg.map[k], indent ? "（上の設定に従う）" : "（当てはまらないものと同じ）")}</select></div>`;
  box.innerHTML = `<hr><b>スプレッドシート監視</b>
    <p class="small muted">Google スプレッドシート（「リンクを知っている全員が閲覧可」にしたもの）に追加した問題・解答解説を、次のデータ更新のときに取り込みます。
    シートの「分野」列ごとに、このサイトのどの分野へ入れるかを決められます。図は「図」列の URL から取得して、問題に付けます。</p>
    <div id="wsheets">${cfg.sheets.map((x, i) => `<div class="advrow"><input data-wn="${i}" value="${esc(x.name || "")}" placeholder="名前（例: CBT）" style="width:30%">
      <input data-wu="${i}" value="${esc(x.url)}" placeholder="https://docs.google.com/spreadsheets/d/…" style="width:60%"><button class="small" data-wd="${i}">削除</button></div>`).join("")}</div>
    <button class="small" id="wadd">＋ スプレッドシートを追加</button>
    ${(d.status || []).length ? `<div class="small muted pre" style="margin-top:6px">前回の取り込み: ${(d.status || []).map((x) => `${esc(x.name)}: ${esc(x.msg || "変更なし")}`).join("\n")}</div>` : ""}
    <label class="field" style="margin-top:10px">分野の対応付け（細かい指定が優先されます）</label>
    ${keys.length ? kinds.map(([kind, ks, pre, dk, dv]) => {
        const majors = [...new Set(ks.map((k) => k.slice(pre.length).split("/")[0]))];
        const tot = ks.reduce((a, k) => a + (found[k] || 0), 0), kopen = S._wopen.has("#" + kind);
        const nset = ks.filter((k) => cfg.map[k]).length;
        return `<div class="wkind"><div class="erow"><button class="ghost small wtog" data-wt="#${kind}">${kopen ? "▾" : "▸"} <b>${kind}</b></button>
            <span class="grow small muted">${tot ? `${tot}問・大分野 ${majors.length}` : "まだ見つかっていません"}${nset ? `（個別指定 ${nset}）` : ""}</span>
            <span class="small muted">当てはまらないもの →</span><select data-wm="${dk}" title="${kind}で、下のどれにも当てはまらない問題を入れる分野">${opt(dv, "")}</select></div>
          <div class="wsubs" ${kopen ? "" : "hidden"}>${majors.map((m) => {
            const mk = pre + m, subs = ks.filter((k) => k.startsWith(mk + "/"));
            const mt = (found[mk] || 0) + subs.reduce((a, k) => a + (found[k] || 0), 0);
            const set = subs.filter((k) => cfg.map[k]).length, open = S._wopen.has(mk);
            return `<div class="wmaj">${row(mk, m + "（すべて）", false, mt)}
              ${subs.length ? `<button class="ghost small wtog" data-wt="${esc(mk)}">${open ? "▾" : "▸"} 小分野 ${subs.length}${set ? `（個別指定 ${set}）` : ""}</button>
              <div class="wsubs" ${open ? "" : "hidden"}>${subs.map((k) => row(k, k.slice(mk.length + 1), true)).join("")}</div>` : ""}</div>`;
          }).join("")}</div></div>`;
      }).join("")
      : `<p class="small muted">シートを登録して一度データ更新すると、見つかった分野がここに並びます。</p>`}
    <div class="row" style="margin-top:10px"><button class="primary small" id="wsave">保存</button><span class="small muted">保存後、次のデータ更新（publish）で反映されます。</span></div>`;
  const sync = () => {
    box.querySelectorAll("[data-wn]").forEach((el) => (cfg.sheets[+el.dataset.wn].name = el.value));
    box.querySelectorAll("[data-wu]").forEach((el) => (cfg.sheets[+el.dataset.wu].url = el.value.trim()));
  };
  box.querySelectorAll("[data-wm]").forEach((el) => (el.onchange = () => {
    let v = el.value;
    if (v === "__new") { v = (prompt("新しい分野の名前（例: CBT）") || "").trim(); if (!v) { el.value = cfg.map[el.dataset.wm] || ""; return; } }
    if (el.dataset.wm === "__dflt") cfg.dflt = v || "CBT";
    else if (el.dataset.wm === "__dfltk") cfg.dflt_kokushi = v || "国試";
    else if (v) cfg.map[el.dataset.wm] = v; else delete cfg.map[el.dataset.wm];
    sync(); renderWatch();
  }));
  box.querySelectorAll("[data-wt]").forEach((el) => (el.onclick = () => {
    const m = el.dataset.wt, sub = el.closest(".wmaj, .wkind").querySelector(":scope > .wsubs");
    if (S._wopen.has(m)) S._wopen.delete(m); else S._wopen.add(m);
    sub.hidden = !S._wopen.has(m);
    el.textContent = el.textContent.replace(/^[▸▾]/, sub.hidden ? "▸" : "▾");
  }));
  box.querySelectorAll("[data-wd]").forEach((el) => (el.onclick = () => { sync(); cfg.sheets.splice(+el.dataset.wd, 1); renderWatch(); }));
  $("#wadd").onclick = () => { sync(); cfg.sheets.push({ name: "", url: "" }); renderWatch(); };
  $("#wsave").onclick = async () => {
    sync();
    try { await call("PUT", "/api/watch", cfg); S._watch = null; toast("保存しました（次のデータ更新で反映）"); renderWatch(); }
    catch (e) { toast("保存できません: " + e.message); }
  };
}

// ---------------------------------------------------------------- 同じ回（例: 24後）のほかの問題を見る
function openGroup(subject, grp, curId) {
  const qs = (S.subjects[subject]?.questions || []).filter((q) => (q.keys || []).some((k) => k[0] === grp));
  const num = (q) => { const k = q.keys.find((x) => x[0] === grp); return [k[1], k[2] || ""]; };
  qs.sort((a, b) => num(a)[0] - num(b)[0] || num(a)[1].localeCompare(num(b)[1], "ja"));
  const d = dialog(`<div id="gv"></div>`);
  const box = $("#gv", d);
  const list = () => {
    box.innerHTML = `<div class="row"><b class="grow">${esc(grp)} の問題（${qs.length}問）</b><button class="ghost" id="gx">閉じる</button></div>
      <div class="glist">${qs.map((q, i) => { const [n, sub] = num(q); const st = status(q);
        return `<button class="gitem ${q.id === curId ? "cur" : ""}" data-gi="${i}"><span class="gnum">問${n}${sub ? `(${esc(sub)})` : ""}</span>
          <span class="small grow">${esc(q.stem.slice(0, 60))}${q.stem.length > 60 ? "…" : ""}</span><span class="gst ${st}">${{ new: "", ok: "○", ng: "×", due: "△" }[st]}</span></button>`; }).join("")}</div>`;
    $("#gx", box).onclick = () => d.close();
    box.querySelectorAll("[data-gi]").forEach((b) => (b.onclick = () => view(+b.dataset.gi, false)));
    const cur = box.querySelector(".gitem.cur"); if (cur) cur.scrollIntoView({ block: "center" });
  };
  const view = (i, shown) => {
    const q = qs[i], [n, sub] = num(q);
    box.innerHTML = `<div class="row"><button class="ghost" id="gl">← 一覧</button><b class="grow center">${esc(grp)} 問${n}${sub ? `(${esc(sub)})` : ""}</b><button class="ghost" id="gx">閉じる</button></div>
      <div class="qhead">${tags(q)}</div><div class="stem pre">${esc(q.stem)}</div>${imgsHtml(q)}
      <div class="opts">${q.options.map((o) => `<div class="opt ${shown && q.answer.includes(o.id) ? "correct" : ""}"><span class="lab">${esc(o.id)}</span>
        <span class="optbody"><span class="pre">${esc((q.flags || []).includes("○×") ? "" : o.text)}</span>${shown && optExpl(q, o) ? `<span class="expl pre">${esc(optExpl(q, o))}</span>` : ""}</span></div>`).join("")}</div>
      ${shown ? `${isW(q) ? "" : `<p class="small">正解: <b>${esc(q.answer.join(", "))}</b></p>`}${explainHtml(q)}` : ""}
      <div class="row" style="margin-top:10px"><button id="gp" ${i ? "" : "disabled"}>‹ 前の問題</button><span class="grow"></span>
        ${shown ? "" : `<button class="primary" id="gs">答えと解説を見る</button>`}<button id="gn" ${i + 1 < qs.length ? "" : "disabled"}>次の問題 ›</button></div>`;
    $("#gl", box).onclick = list; $("#gx", box).onclick = () => d.close();
    $("#gp", box).onclick = () => view(i - 1, false); $("#gn", box).onclick = () => view(i + 1, false);
    $("#gs", box) && ($("#gs", box).onclick = () => view(i, true));
    box.querySelectorAll("[data-grp]").forEach((b) => (b.onclick = () => { if (b.dataset.grp !== grp) { d.close(); openGroup(subject, b.dataset.grp, q.id); } else list(); }));
    bindImgs(box);
    d.scrollTop = 0;
  };
  list();
}

function renderEveryone() {
  S.view = "everyone"; setTitle("みんなの進捗");
  const users = Object.keys(S.all);
  for (const n of S.names) if (!users.includes(n)) users.push(n);
  if (!users.includes(S.user)) users.push(S.user);
  const recOf = (u) => (u === S.user ? rec : (q) => progOf(S.all[u] || {}, q) || (seedFor(u) && q.seed ? { res: q.seed, due: q.seed === "ok" ? Infinity : 0 } : null));
  const lastOf = (u) => {
    const p = u === S.user ? S.progress : S.all[u] || {};
    const t = Math.max(0, ...Object.values(p).map((r) => r.last || 0));
    return t ? new Date(t).toLocaleDateString("ja-JP", { month: "numeric", day: "numeric" }) : "-";
  };
  const pct = (a, b) => (b ? Math.round((100 * a) / b) : 0);
  const block = (title, qs0) => {
    const qs = qs0.filter(ruleOk);
    const rows = users.map((u) => ({ u, s: summarize(qs, recOf(u)) })).filter((r) => r.u === S.user || r.s.done)
      .sort((a, b) => b.s.done - a.s.done || (a.u === S.user ? -1 : 1));
    const best = Math.max(1, ...rows.map((r) => r.s.done));
    return `<div class="card"><div class="row"><b class="grow">${esc(title)}</b><span class="small muted">全 ${qs.length} 問</span></div>
      ${rows.map(({ u, s }) => {
        const dueOnly = s.due - s.ng, okFresh = s.done - s.ng - dueOnly, w = (x) => (s.total ? (100 * x) / s.total : 0);
        const acc = s.done ? pct(s.done - s.ng, s.done) : null;
        return `<div class="erow ${u === S.user ? "me" : ""}"><div class="ename">${esc(u)}${u === S.user ? ' <span class="tag">自分</span>' : ""}
            ${s.done === best && s.done ? ' <span title="いちばん進んでいる">🏅</span>' : ""}</div>
          <div class="ebar"><div class="bar big"><i class="b-ok" style="width:${w(okFresh)}%"></i><i class="b-due" style="width:${w(dueOnly)}%"></i><i class="b-ng" style="width:${w(s.ng)}%"></i></div>
          <div class="estat"><span><b>${pct(s.done, s.total)}%</b> 解答済 ${s.done}/${s.total}</span>
            <span>正答率 <b class="${acc === null ? "" : acc >= 80 ? "ok-t" : acc < 60 ? "ng-t" : ""}">${acc === null ? "-" : acc + "%"}</b></span>
            <span>要復習 ${s.ng}</span><span class="muted">最終 ${lastOf(u)}</span></div></div></div>`;
      }).join("")}
      ${rows.length <= 1 ? `<p class="small muted">ほかのユーザーの記録はまだありません。</p>` : ""}</div>`;
  };
  app().innerHTML = `<div class="card small"><div class="row"><span class="grow">
      <span class="lg"><i class="b-ok"></i>正解済</span><span class="lg"><i class="b-due"></i>復習期限</span><span class="lg"><i class="b-ng"></i>要復習</span><span class="lg"><i></i>未着手</span></span>
      <button id="reload" class="small">最新にする</button></div></div>
    ${block("全科目", Object.values(S.byId))}
    ${S.index.subjects.map((s) => block(s.name, S.subjects[s.name].questions)).join("")}`;
  $("#reload").onclick = async () => { await pullProgress(); renderEveryone(); };
}

// ---------------------------------------------------------------- quiz
function startQuiz(qs, subject, opts = {}) {
  if (!qs.length) { toast("該当する問題がありません"); return; }
  S.curSubject = subject || null;
  S.session = { qs, i: 0, results: [], subject, picked: new Set(), answered: false, hint: false, single: !!opts.single, back: opts.back || null };
  renderQuestion();
}
const isW = (q) => q.kind === "written" || q.fmt === "written"; // 選択肢のない記述・計算形式
const keyLabel = (k) => `${k[0]} 問${k[1]}${k[2] ? `(${k[2]})` : ""}`;
function tags(q) {
  const t = [`<span class="tag">${KIND[q.kind] || q.kind}</span>`];
  if (q.unit) t.push(`<span class="tag gray">${esc(q.unit)}</span>`);
  if (q.keys?.length && q.kind !== "original") {
    for (const k of q.keys) t.push(`<button class="tag gray srcbtn" data-grp="${esc(k[0])}" data-num="${k[1]}" data-sub="${esc(k[2])}" title="同じ回のほかの問題を見る">${esc(keyLabel(k))}</button>`);
  } else t.push(`<span class="tag gray">${esc(q.kind === "original" ? q.label : q.source)}</span>`);
  for (const f of q.flags || []) {
    if (f === "画像" && q.images?.length) continue;
    t.push(`<span class="tag warn">${esc(f === "画像" ? "画像あり（未掲載）" : f)}</span>`);
  }
  return t.join("");
}
function bindSrc(root, q) {
  root.querySelectorAll("[data-grp]").forEach((b) => (b.onclick = (e) => { e.stopPropagation(); openGroup(q.subject, b.dataset.grp, q.id); }));
}

// ---------------------------------------------------------------- 問題の画像
const IMG = new Map();
function imgUrl(id) {
  if (String(id).startsWith("local:")) return memoImgUrl(id); // 送信待ちで端末に保管中の図
  if (!IMG.has(id)) {
    const p = call("GET", "/api/img/" + id, null, true).then((r) => r.blob()).then((b) => URL.createObjectURL(b));
    p.catch(() => IMG.delete(id));
    IMG.set(id, p);
  }
  return IMG.get(id);
}
function imgsHtml(q) {
  if (!q.images?.length) return "";
  if (!S.online) return `<p class="small muted">（画像 ${q.images.length} 枚：同期サーバーに接続すると表示されます）</p>`;
  return `<div class="qimgs">${q.images.map((i) => `<figure><img data-img="${esc(i.id)}" alt="${esc(i.cap || "画像")}" ${i.w ? `width="${i.w}" height="${i.h}"` : ""} loading="lazy">
    ${i.cap ? `<figcaption>${esc(i.cap)}</figcaption>` : ""}</figure>`).join("")}</div>`;
}
function bindImgs(root = app()) {
  root.querySelectorAll("img[data-img]").forEach(async (el) => {
    el.onclick = (e) => {
      e.stopPropagation();
      const d = dialog(`<img src="${el.src}" style="width:100%;height:auto;display:block"><p class="small muted">${esc(el.alt)}</p><div class="row end"><button class="primary" id="x">閉じる</button></div>`);
      d.querySelector("#x").onclick = () => d.close();
    };
    try { el.src = await imgUrl(el.dataset.img); } catch { el.alt = "画像を読み込めません"; el.removeAttribute("width"); el.removeAttribute("height"); }
  });
}

// ---------------------------------------------------------------- 解説（複数ユーザー由来）
function exRich(q, v) {
  const e = exText(q, v), o = Object.values(exOpts(q, v)).join("");
  return (e + o).replace(/\s/g, "").length;
}
const exIsBase = (q, v) => q.ex && v === q.ex[0]; // 最初の版は、サイトでの修正版が当たった本体の値を使う
const exText = (q, v) => (exIsBase(q, v) ? q.explanation : v.e) || "";
const exOpts = (q, v) => (exIsBase(q, v) ? Object.fromEntries(q.options.filter((o) => o.expl).map((o) => [o.id, o.expl])) : v.o || {});
function exPick(q) { // → { main, others } / null（解説が1つだけの問題）
  if (!q.ex || q.ex.length < 2) return null;
  let vs = q.ex.filter((v) => !S.removed.has(v.b));
  if (vs.length < 2) return vs.length ? { main: vs[0], others: [] } : null;
  if (vs.some((v) => exRich(q, v) > SHORT_EX)) vs = vs.filter((v) => exRich(q, v) > SHORT_EX); // 極端に短い解説は捨てる
  const prefs = [S.settings.exUser, S.user, S.index.owner].filter(Boolean);
  const latest = [...vs].sort((a, b) => (b.at || 0) - (a.at || 0))[0];
  const main = prefs.map((u) => vs.find((v) => v.by === u)).find(Boolean) || latest;
  return { main, others: vs.filter((v) => v !== main).sort((a, b) => (b.at || 0) - (a.at || 0)) };
}
const optExpl = (q, o) => { const P = exPick(q); return P ? exOpts(q, P.main)[o.id] || "" : o.expl || ""; };
function exBlock(q, v, withOpts, cls = "") {
  const opts = withOpts ? Object.entries(exOpts(q, v)).sort() : [];
  return `<div class="exv ${cls}"><div class="exby">${esc(v.by || "（不明）")} の解説${v.ans ? `<span class="tag warn">この解説での正解: ${esc(v.ans.join(", "))}</span>` : ""}</div>
    ${exText(q, v) ? `<div class="pre">${esc(exText(q, v))}</div>` : ""}
    ${opts.length ? `<div class="pre small">${opts.map(([id, t]) => `${esc(id)}: ${esc(t)}`).join("\n")}</div>` : ""}
    ${v.n ? `<div class="note pre">${esc(v.n)}</div>` : ""}</div>`;
}
function explainHtml(q, sups = []) {
  const P = exPick(q), mode = S.settings.exMode;
  let body;
  if (!P) body = q.explanation ? `<div class="pre">${esc(q.explanation)}</div>` : "";
  else if (mode === "parallel") body = [P.main, ...P.others].map((v, i) => exBlock(q, v, i > 0, i ? "" : "main")).join("");
  else {
    body = `${exText(q, P.main) ? `<div class="pre">${esc(exText(q, P.main))}</div>` : ""}
      ${P.main.ans ? `<p class="small"><span class="tag warn">この解説での正解: ${esc(P.main.ans.join(", "))}</span></p>` : ""}
      ${P.others.length ? `<p class="small muted exsrc">解説: ${esc(P.main.by)}${mode === "single" ? `（ほか ${P.others.length} 人の解説あり）` : ""}</p>` : ""}`;
    if (mode === "prefer" && P.others.length) body += `<div class="exothers"><div class="small">他のユーザーの解説：</div>${P.others.map((v) => exBlock(q, v, true)).join("")}</div>`;
  }
  if (!body && !q.note && !sups.length) return "";
  return `<div class="explain">${body}${q.note ? `<div class="note pre">${esc(q.note)}</div>` : ""}
    ${sups.length ? `<div class="sups"><b class="small">AI補足</b>${sups.map(supHtml).join("")}</div>` : ""}</div>`;
}
function dots() {
  const s = S.session;
  return `<div class="progress-dots">${s.qs.map((_, k) => `<i class="${k < s.results.length ? (s.results[k].ok ? "ok" : "ng") : k === s.i ? "cur" : ""}"></i>`).join("")}</div>`;
}
function supHtml(x) {
  return `<div class="sup"><div class="small muted">${esc(x.title || "AI補足")}（${esc(x.by)}）
    <button class="ghost small" data-supdel="${x.id}">削除</button></div><div class="pre small">${md(x.body)}</div></div>`;
}
function bindSupDelete(rerender) {
  app().querySelectorAll("[data-supdel]").forEach((b) => (b.onclick = async () => {
    if (!confirm("この補足を削除しますか？")) return;
    await call("DELETE", "/api/supplement?id=" + b.dataset.supdel); await pullSups(); rerender();
  }));
}

function renderQuestion() {
  const s = S.session, q = s.qs[s.i];
  S.view = "quiz"; setTitle(`${s.i + 1} / ${s.qs.length}`);
  const multi = q.answer.length > 1;
  const optHtml = q.options.map((o) => {
    let cls = "opt", mark = "";
    if (s.picked.has(o.id)) cls += " sel";
    if (s.answered) {
      if (q.answer.includes(o.id)) { cls += " correct"; mark = "正解"; }
      else if (s.picked.has(o.id)) { cls += " wrong"; mark = "×"; }
    }
    const oe = s.answered ? optExpl(q, o) : "";
    const ex = oe ? `<span class="expl pre">${esc(oe)}</span>` : "";
    const tf = (q.flags || []).includes("○×");
    return `<button class="${cls}${tf ? " tf" : ""}" data-o="${esc(o.id)}" ${s.answered ? "disabled" : ""}>
      <span class="lab">${esc(o.id)}</span><span class="optbody"><span class="pre">${esc(tf ? "" : o.text)}</span>${ex}</span><span class="mark">${mark}</span></button>`;
  }).join("");
  let after = "";
  if (s.answered && !isW(q)) {
    const r = s.results[s.i];
    after = `<div class="verdict ${r.ok ? "ok" : "ng"}">${r.ok ? "正解" : "不正解"}　<span class="small muted">正解: ${esc(q.answer.join(", "))}</span></div>`;
  }
  const sups = s.answered ? supsFor(q) : [];
  const explain = s.answered ? explainHtml(q, sups) : "";
  let buttons;
  if (isW(q)) {
    buttons = s.answered ? (s.results[s.i] ? `<button class="primary" id="next">${s.i + 1 < s.qs.length ? "次へ" : "結果を見る"} <kbd>Enter</kbd></button>`
      : `<button data-self="0">できなかった</button><button class="primary" data-self="1">できた</button>`)
      : `<button class="primary" id="reveal">答えを見る</button>`;
  } else {
    buttons = s.answered ? `<button class="primary" id="next">${s.i + 1 < s.qs.length ? "次へ" : "結果を見る"} <kbd>Enter</kbd></button>`
      : `<button class="primary" id="submit" ${s.picked.size ? "" : "disabled"}>回答する <kbd>Enter</kbd></button>`;
  }
  app().innerHTML = `
    <div class="row" style="margin-bottom:10px">${dots()}<span class="grow"></span>
      ${S.online ? `<button class="ghost small" id="qlink" title="この問題を他の科目の問題集にも入れる">📂 他の科目にも${linkedTo(q).length ? `（${linkedTo(q).length}）` : ""}</button>` : ""}
      <button class="ghost small" id="report">不備を報告・修正</button></div>
    <div class="card">
      <div class="qhead">${tags(q)}</div>
      <div class="stem pre">${esc(q.stem)}</div>${imgsHtml(q)}
      ${multi && !s.answered ? `<p class="small muted">${q.answer.length}つ選んでください</p>` : ""}
      <div class="opts">${optHtml}</div>
      ${s.hint || s.answered ? (q.hint ? `<div class="hint pre">💡 ${esc(q.hint)}</div>` : "") : ""}
      ${after}${explain}
      ${s.answered ? `<div id="qgloss"></div>` : ""}
    </div>
    <div class="actions row end">
      ${!s.answered && q.hint ? `<button id="hintb" ${s.hint ? "disabled" : ""}>ヒント <kbd>H</kbd></button>` : ""}
      ${s.i > 0 ? `<button id="prevq">‹ 前の問題</button>` : ""}
      ${s.answered && S.online ? `<button id="askb">AIに質問</button>` : ""}
      ${s.answered && S.online && !hasSlides(q) && slideFiles(q.subject).length ? `<button id="slb">スライドを関連付け</button>` : ""}
      ${s.answered && hasSlides(q) ? `<button id="slb">関連スライドを開く</button>` : ""}
      ${s.answered ? resButtons(q) : ""}
      <span class="grow"></span>${buttons}
    </div>
    <div id="memobox"></div><div id="qabox"></div><div id="askbox"></div>`;
  $("#prevq") && ($("#prevq").onclick = prevQ);
  app().querySelectorAll("[data-o]").forEach((b) => (b.onclick = () => choose(b.dataset.o)));
  $("#hintb") && ($("#hintb").onclick = () => { s.hint = true; renderQuestion(); });
  $("#submit") && ($("#submit").onclick = submit);
  $("#next") && ($("#next").onclick = next);
  $("#reveal") && ($("#reveal").onclick = () => { s.answered = true; renderQuestion(); });
  $("#report").onclick = () => openReport(q, renderQuestion);
  $("#qlink") && ($("#qlink").onclick = () => openLinks(q, renderQuestion));
  $("#askb") && ($("#askb").onclick = () => mountChat($("#askbox"), q.subject, q));
  $("#slb") && ($("#slb").onclick = () => { SV.g = "slides"; openSlides(q.subject, q); });
  bindResButtons(q);
  if (SV.open) { if (s.answered && hasGroup(q, SV.g)) openSlides(q.subject, q, true); else if (!s.answered) slidesNeutral(q.subject); }
  app().querySelectorAll("[data-self]").forEach((b) => (b.onclick = () => {
    const ok = b.dataset.self === "1";
    s.results[s.i] = { q, ok, picked: ok ? "自己採点○" : "自己採点×" }; record(q, ok); next();
  }));
  bindSupDelete(renderQuestion);
  bindSrc(app(), q); bindImgs();
  if (s.answered) drawQGloss($("#qgloss"), q);
  if (s.answered && S.online) { mountMemo($("#memobox"), q); drawQaFor($("#qabox"), q); }
  if (SV.open) { SV.optQ = q; drawOptBar(); }
  if (s.answered && S.chats[q.id]?.length) mountChat($("#askbox"), q.subject, q);
  window.scrollTo({ top: 0 });
}
function choose(id) {
  const s = S.session, q = s.qs[s.i];
  if (s.answered) return;
  if (q.answer.length > 1) s.picked.has(id) ? s.picked.delete(id) : s.picked.add(id);
  else { s.picked.clear(); s.picked.add(id); }
  renderQuestion();
}
function submit() {
  const s = S.session, q = s.qs[s.i];
  if (!s.picked.size) return;
  const ok = s.picked.size === q.answer.length && q.answer.every((a) => s.picked.has(a));
  s.results[s.i] = { q, ok, picked: [...s.picked].join(",") };
  s.answered = true; record(q, ok); renderQuestion();
}
function gotoQ(i) { // 回答済みの問題に戻ったときは、そのときの選択と解説をそのまま見せる（記録は二重に付けない）
  const s = S.session, r = s.results[i];
  s.i = i; s.hint = false; s.answered = !!r;
  s.picked = new Set(r && typeof r.picked === "string" && !/^(自己|カード)/.test(r.picked) ? r.picked.split(",") : []);
  if (s.i >= s.qs.length) { if (s.back) s.back(); else if (s.single) renderSubject(s.subject); else renderResult(); } else renderQuestion();
}
function next() { gotoQ(S.session.i + 1); }
function prevQ() { if (S.session.i > 0) gotoQ(S.session.i - 1); }
function claudeText(results, subject) {
  const d = new Date().toISOString().slice(0, 10);
  const lines = results.map((r) => {
    const q = r.q;
    const name = q.kind === "original" ? q.label : `${q.label}「${q.stem.slice(0, 18)}…」`;
    return `${name} ${r.ok ? "正" : "誤"}（選択: ${r.picked}）`;
  });
  return `【クイズ結果】${subject || [...new Set(results.map((r) => r.q.subject))].join("・")} ${d}\n${lines.join("\n")}`;
}
function renderResult() {
  const s = S.session, ok = s.results.filter((r) => r.ok).length;
  S.view = "result"; setTitle("結果");
  pushProgress();
  const wrong = s.results.filter((r) => !r.ok).map((r) => r.q);
  app().innerHTML = `<div class="card center"><div class="verdict ${ok === s.results.length ? "ok" : ""}" style="font-size:28px">${ok} / ${s.results.length}</div></div>
  <div class="card"><ol class="result-list">${s.results.map((r) => `<li><span class="${r.ok ? "ok-t" : "ng-t"}">${r.ok ? "○" : "×"}</span>
     <span class="small">${esc(r.q.stem.slice(0, 50))}${r.q.stem.length > 50 ? "…" : ""}</span> <span class="small muted">（${esc(r.q.label)}）</span></li>`).join("")}</ol></div>
  <div class="row">
    <button class="primary" id="again">次の ${S.settings.n} 問</button>
    <button id="wrong" ${wrong.length ? "" : "disabled"}>間違えた問題をもう一度</button>
    <button id="cards">この回をカードで復習</button>
    <button id="copy">Claude用に結果をコピー</button>
  </div>`;
  $("#again").onclick = () => startQuiz(pick(pool(s.subject), S.settings.n, "normal"), s.subject);
  $("#wrong").onclick = () => startQuiz(shuffle([...wrong]), s.subject);
  $("#cards").onclick = () => startCards(s.results.map((r) => r.q), s.subject);
  $("#copy").onclick = () => copy(claudeText(s.results, s.subject));
}
async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast("コピーしました"); }
  catch { app().insertAdjacentHTML("beforeend", `<textarea style="width:100%;height:160px;margin-top:10px">${esc(text)}</textarea>`); }
}

// ---------------------------------------------------------------- report / fix
function dialog(html) {
  const d = document.createElement("dialog");
  d.innerHTML = `<div class="dlg">${html}</div>`;
  document.body.append(d); d.showModal();
  d.addEventListener("close", () => d.remove());
  return d;
}
const FMT_OPTS = [["auto", "AIに判断させる"], ["ox", "○×（正誤）問題"], ["single", "選択肢から1つ選ぶ"], ["multi", "選択肢から複数選ぶ"], ["written", "記述問題"]];
function openReport(q, rerender) {
  if (!S.online) { // オフラインでは AI での直しは使えないので、手で直す画面を開く（保存は端末に保管→つながったら送る）
    toast("オフラインのため「手で直す」を開きます（保存はつながったときに送ります）");
    return openManual(q, rerender);
  }
  const fixed = (q.flags || []).includes("修正済");
  const d = dialog(`<h3>この問題の不備を直す</h3>
    <p class="small muted">${esc(q.label)}</p>
    <div class="rtabs row">
      <button class="small primary" data-rt="fmt">形式を作り直す</button>
      <button class="small" data-rt="cnt">問題・選択肢・正解の誤り</button>
      <button class="small" data-rt="fig">図を追加</button>
      <button class="small" data-rt="man">手で直す</button></div>
    <section data-rs="fmt">
      <p class="small muted">「○×問題なのに記述になっている」「選択肢が崩れている」など。元のセルの内容から、指定した形式で作り直します。</p>
      <label class="field">本来の形式</label>
      <select id="tg">${FMT_OPTS.map(([k, l]) => `<option value="${k}" ${k === "auto" ? "selected" : ""}>${l}</option>`).join("")}</select>
      <label class="field">どこがおかしいか（任意。書くとAIが直しやすくなります）</label>
      <textarea id="cm" rows="3" placeholder="例：○×問題なのに記述扱い／最後の選択肢に次の問題文が混ざっている"></textarea>
      <div class="row" style="margin-top:10px"><button class="primary" id="ai">AIで作り直す</button>
        <button id="only">報告だけ（次回の publish でAIが直す）</button></div></section>
    <section data-rs="cnt" hidden>
      <p class="small muted">問題文・選択肢・正解・解説の誤りを書いてください。AIが内容を確かめ、正しい指摘なら訂正して解説に【訂正】として残します（指摘が当たらないと判断したら理由を返します）。</p>
      <textarea id="cm2" rows="4" placeholder="例：正解は c ではなく d。月経の『開始』とともに減弱・消失するので…"></textarea>
      <div class="row" style="margin-top:10px"><button class="primary" id="ai2">AIで確かめて訂正</button>
        <button id="only2">報告だけ（次回の publish でAIが確かめる）</button></div></section>
    <section data-rs="fig" hidden>
      <p class="small muted">画像ファイルを選ぶか、この枠をクリックしてから貼り付け（Ctrl+V / ⌘V）。スクリーンショットや PDF のページを切り取った画像でかまいません。全員に反映されます。</p>
      <div id="pz" class="pastezone" tabindex="0">ここをクリックして貼り付け／<label class="linklike">ファイルを選ぶ<input type="file" id="ff" accept="image/*" multiple hidden></label></div>
      <div id="pv" class="figprev"></div>
      <label class="field">説明（任意。例：図1 肝生検 HE 染色）</label><input id="fc">
      ${q.images?.length ? `<p class="small" style="margin-top:8px">今の図（チェックを外すと取り除きます）</p><div class="figprev">${q.images.map((i, k) =>
        `<label class="figitem"><img data-img="${esc(i.id)}" alt=""><span><input type="checkbox" data-keep="${k}" checked> 残す</span></label>`).join("")}</div>` : ""}
      <div class="row" style="margin-top:10px"><button class="primary" id="figsave">保存（全員に反映）</button></div></section>
    <div class="row" style="margin-top:12px">${fixed ? `<button id="revert">修正前に戻す</button>` : ""}<span class="grow"></span><button id="close">閉じる</button></div>
    <p class="small" id="st"></p>`);
  const st = $("#st", d);
  const busy = (on) => d.querySelectorAll("button, textarea, select, input").forEach((b) => (b.disabled = on));
  d.querySelectorAll("[data-rt]").forEach((b) => (b.onclick = () => {
    if (b.dataset.rt === "man") { d.close(); openManual(q, rerender); return; }
    d.querySelectorAll("[data-rt]").forEach((x) => x.classList.toggle("primary", x === b));
    d.querySelectorAll("[data-rs]").forEach((x) => (x.hidden = x.dataset.rs !== b.dataset.rt));
    st.textContent = "";
  }));
  bindImgs(d);
  const send = async (ai, mode) => {
    const comment = (mode === "content" ? $("#cm2", d) : $("#cm", d)).value.trim();
    if (mode === "content" && !comment) { st.textContent = "どこがどう誤っているかを書いてください"; return; }
    st.textContent = ai ? "AIが直しています…（10〜40秒）" : "送信中…";
    busy(true);
    try {
      const body_ = { qid: q.id, subject: q.subject, raw_hash: q.rh, raw: q.raw, comment, question: q, ai, mode, target: $("#tg", d).value };
      let r;
      try { r = await call("POST", "/api/report", body_, false, { noQueue: true }); }
      catch (e) { // 報告だけ（AI なし）なら、送れないときは端末に保管してあとで送る
        if (ai || !canRetry(e)) throw e;
        await queueApi("POST", "/api/report", body_, e.message); busy(false);
        st.textContent = "サーバーに送れないため、報告をこの端末に保管しました。送れるようになったら自動で送ります。"; return;
      }
      if (ai && r.fixed) {
        applyOverride({ qid: q.id, data: r.fixed, raw_hash: q.rh });
        toast(r.note ? "訂正しました：" + r.note : "直しました（全員に反映されます）"); d.close(); rerender(); return;
      }
      st.textContent = ai ? `AIでは直せませんでした：${r.reason || ""}　報告は記録したので、次回の publish でも確認します。「手で直す」も使えます。`
        : "報告しました。次回の publish のときに AI が直します（直せなかったものはビルドの報告に残ります）。";
    } catch (e) { st.textContent = "失敗: " + e.message; }
    busy(false);
  };
  $("#ai", d).onclick = () => send(true, "format");
  $("#only", d).onclick = () => send(false, "format");
  $("#ai2", d).onclick = () => send(true, "content");
  $("#only2", d).onclick = () => send(false, "content");
  // 図の追加
  const pend = [];
  const addFiles = async (files) => {
    for (const f of files) {
      if (!/^image\//.test(f.type)) continue;
      const blob = await shrinkImage(f);
      pend.push(blob);
      const u = URL.createObjectURL(blob);
      $("#pv", d).insertAdjacentHTML("beforeend", `<span class="figitem"><img src="${u}" alt=""></span>`);
    }
  };
  $("#ff", d).onchange = (e) => addFiles([...e.target.files]);
  $("#pz", d).onpaste = (e) => { e.preventDefault(); addFiles([...(e.clipboardData?.files || [])]); };
  $("#pz", d).ondragover = (e) => e.preventDefault();
  $("#pz", d).ondrop = (e) => { e.preventDefault(); addFiles([...(e.dataTransfer?.files || [])]); };
  $("#figsave", d).onclick = async () => {
    const keep = (q.images || []).filter((_, k) => { const c = d.querySelector(`[data-keep="${k}"]`); return !c || c.checked; });
    if (!pend.length && keep.length === (q.images || []).length) { st.textContent = "追加する画像を選ぶか、貼り付けてください"; return; }
    busy(true);
    try {
      const added = []; let qErr = null;
      for (let i = 0; i < pend.length; i++) {
        st.textContent = `画像を送信中 ${i + 1}/${pend.length}…`;
        let id;
        try { id = (await putQimg(pend[i])).id; }
        catch (e) { // 送れなければ端末に保管して、あとで送る
          if (!canRetry(e)) throw e;
          const lid = Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
          await OB.put({ k: "qimg:" + lid, kind: "qimg", blob: pend[i], type: pend[i].type, at: Date.now() });
          id = "local:" + lid; qErr = e;
        }
        const bm = await createImageBitmap(pend[i]).catch(() => null);
        added.push({ id, w: bm?.width || 0, h: bm?.height || 0, cap: $("#fc", d).value.trim() });
      }
      const data = { ...(S.ovs?.[q.id] || {}), images: [...keep, ...added] };
      const local = data.images.some((x) => String(x.id).startsWith("local:"));
      const r = local ? await queueApi("POST", "/api/override", { qid: q.id, data, raw_hash: q.rh }, qErr?.message || S.obLast?.why || "")
        : await call("POST", "/api/override", { qid: q.id, data, raw_hash: q.rh });
      applyOverride({ qid: q.id, data, raw_hash: q.rh }); d.close(); rerender(); if (!r.queued) toast("図を保存しました（全員に反映されます）");
    } catch (e) { st.textContent = "保存できません: " + e.message; busy(false); }
  };
  $("#close", d).onclick = () => d.close();
  $("#revert", d) && ($("#revert", d).onclick = async () => {
    if (!confirm("この問題のサイト上の修正（追加した図も含む）をすべて取り消しますか？")) return;
    await call("DELETE", "/api/override?qid=" + encodeURIComponent(q.id)); revertLocal(q.id); d.close(); rerender(); toast("元に戻しました");
  });
}
// 大きな画像は長辺 2000px の JPEG に縮める（PNG のスクリーンショットで 1.5MB 以下ならそのまま）
async function shrinkImage(f) {
  if (f.size <= 1.5 * 1048576 && /png|jpeg|webp|gif/.test(f.type)) return f;
  const bm = await createImageBitmap(f);
  const r = Math.min(1, 2000 / Math.max(bm.width, bm.height));
  const c = document.createElement("canvas");
  c.width = Math.round(bm.width * r); c.height = Math.round(bm.height * r);
  const g = c.getContext("2d"); g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height); g.drawImage(bm, 0, 0, c.width, c.height);
  return await new Promise((res) => c.toBlob(res, "image/jpeg", 0.85));
}
function openManual(q, rerender) {
  const d = dialog(`<h3>手で直す</h3>
    <label class="field">問題文</label><textarea id="stem" rows="5">${esc(q.stem)}</textarea>
    <label class="field">選択肢（1行に1つ。「a. 本文」の形。記述問題なら空）</label>
    <textarea id="opts" rows="7">${esc(q.options.map((o) => `${o.id}. ${o.text}`).join("\n"))}</textarea>
    <label class="field">正解（記号をカンマ区切り。例: a, c）</label><input id="ans" value="${esc(q.answer.join(", "))}">
    <label class="field">選択肢ごとの解説（「a. 解説」の形。複数行もOK。空のままなら解説なし）</label>
    <textarea id="oex" rows="8">${esc(q.options.map((o) => `${o.id}. ${o.expl || ""}`).join("\n"))}</textarea>
    <label class="field">解説</label><textarea id="ex" rows="${isW(q) ? 14 : 5}">${esc(q.explanation)}</textarea>
    ${isW(q) ? `<fieldset class="wkedit"><legend>記述カードのキーワードとヒント</legend>
      <label class="field">ヒントの出し方（［］で区切っていないキーワード）</label>
      <select id="wkm">${W_MODES.map(([k, l]) => `<option value="${k}" ${k === (q.wkm || "auto") ? "selected" : ""}>${l}</option>`).join("")}</select>
      <label class="field">キーワード（1行に1つ。<b>見せる部分［隠す部分］見せる部分</b> の形で区切る。［］がなければ上の出し方）</label>
      <textarea id="wk" rows="7">${esc(wParse(q).kws.map(wToLine).join("\n"))}</textarea>
      <div class="row" style="gap:6px;margin-top:4px"><button type="button" class="small" id="wkauto">解説から作り直す</button>
        <span class="small muted grow" id="wkst">${Array.isArray(q.wk) ? "手で直したキーワードを使っています" : "解説の【外せないキーワード】から自動で作っています"}</span></div>
      <div class="small muted" id="wkpv"></div></fieldset>` : ""}
    <div class="row" style="margin-top:10px"><button class="primary" id="save">保存（全員に反映）</button><button id="split" title="複数の問題が1つにまとまっているとき">✂ 複数の問題に分割…</button><span class="grow"></span><button id="close">閉じる</button></div>
    <p class="small" id="st"></p>`);
  $("#close", d).onclick = () => d.close();
  $("#split", d).onclick = () => { d.close(); openSplit(q, rerender); };
  let wkCustom = Array.isArray(q.wk);
  const autoKw = () => wParse({ ...q, explanation: $("#ex", d).value, wk: null, wkm: $("#wkm", d).value }).kws.map(wToLine).join("\n");
  const wkPv = () => { const ks = $("#wk", d).value.split("\n").map((l) => wLine(l, $("#wkm", d).value)).filter(Boolean);
    $("#wkpv", d).innerHTML = ks.length ? "見え方：" + ks.map((k) => `${esc(k.pre)}<span class="wk-blind wk-bar" title="${esc(k.ans)}">${"　".repeat(Math.min(6, Math.max(2, k.ans.length / 2)))}</span>${esc(k.post)}`).join("　／　") : "キーワードなし（模範解答だけのカードになります）"; };
  if ($("#wk", d)) {
    wkPv();
    $("#wk", d).oninput = () => { wkCustom = true; $("#wkst", d).textContent = "手で直したキーワードを使います"; wkPv(); };
    $("#wkm", d).onchange = () => { if (!wkCustom) $("#wk", d).value = autoKw(); wkPv(); };
    $("#ex", d).addEventListener("input", () => { if (!wkCustom) { $("#wk", d).value = autoKw(); wkPv(); } });
    $("#wkauto", d).onclick = () => { wkCustom = false; $("#wk", d).value = autoKw(); $("#wkst", d).textContent = "解説の【外せないキーワード】から自動で作ります"; wkPv(); };
  }
  $("#save", d).onclick = async () => {
    const prev = {}; let cur = null; // 「id. 解説」で始まる行から次の記号の行まで＝その選択肢の解説
    const ids = new Set($("#opts", d).value.split("\n").map((l) => l.trim()).filter(Boolean).map((l) => (l.match(/^(\S+?)[.．:：)）]\s*/) || l.match(/^(\S+)\s+/) || [null, l])[1]));
    $("#oex", d).value.split("\n").forEach((l) => {
      const m = l.match(/^\s*(\S+?)[.．:：)）]\s*(.*)$/);
      if (m && ids.has(m[1])) { cur = m[1]; prev[cur] = m[2]; } else if (cur) prev[cur] += "\n" + l;
    });
    Object.keys(prev).forEach((k) => (prev[k] = prev[k].trim()));
    const options = $("#opts", d).value.split("\n").map((l) => l.trim()).filter(Boolean).map((l) => {
      const m = l.match(/^(\S+?)[.．:：)）]\s*(.*)$/) || l.match(/^(\S+)\s+(.*)$/) || [null, l, ""];
      return { id: m[1], text: m[2], expl: prev[m[1]] || "" };
    });
    const data = {
      kind: options.length ? (q.kind === "written" ? "past" : q.kind) : "written",
      stem: $("#stem", d).value.trim(), options, explanation: $("#ex", d).value,
      answer: options.length ? $("#ans", d).value.split(/[,、\s]+/).filter(Boolean) : [], hint: q.hint,
      ...(q.images?.length ? { images: q.images } : {}),
    };
    if ($("#wk", d)) { data.wkm = $("#wkm", d).value === "auto" ? null : $("#wkm", d).value; data.wk = wkCustom ? $("#wk", d).value.split("\n").map((l) => l.trim()).filter(Boolean) : null; }
    const body = { qid: q.id, data, raw_hash: q.rh };
    try {
      let r;
      if (!S.online) r = await queueApi("POST", "/api/override", body, "オフライン");
      else try { r = await call("POST", "/api/override", body); } catch (e) { if (!canRetry(e)) throw e; r = await queueApi("POST", "/api/override", body, e.message); }
      applyOverride(body); d.close(); rerender();
      toast(r?.queued ? "端末に保存しました（つながったら自動で送ります）" : "保存しました");
    } catch (e) { $("#st", d).textContent = "保存できません: " + e.message; }
  };
}

// ---------------------------------------------------------------- AIに質問
function openUnitPicker(subject, unit) { // 単元の問題を一覧から1問選んで、出題→解説（「N問ずつ」の設定は使わない）
  const qs = S.subjects[subject].questions.filter((q) => (q.subject !== subject ? LINK_UNIT : q.unit) === unit);
  const d = dialog(`<div class="row"><b class="grow">${esc(unit)} の問題（${qs.length}問）</b><button class="ghost" id="ux">閉じる</button></div>
    <div class="glist">${qs.map((q, i) => { const st = status(q);
      return `<button class="gitem" data-ui="${i}"><span class="gnum">${esc(q.label || "")}</span><span class="small grow">${esc(q.stem.slice(0, 60))}${q.stem.length > 60 ? "…" : ""}</span>
      <span class="gst ${st}">${{ new: "", ok: "○", ng: "×", due: "△" }[st]}</span></button>`; }).join("")}</div>`);
  $("#ux", d).onclick = () => d.close();
  d.querySelectorAll("[data-ui]").forEach((b) => (b.onclick = () => { d.close(); startQuiz([qs[+b.dataset.ui]], subject, { single: true, unit }); }));
}
function renderAskPage(subject) {
  S.curSubject = subject;
  S.view = "ask"; setTitle(`AIに質問（${subject}）`);
  app().innerHTML = `<div class="card small muted">科目「${esc(subject)}」の学習ノート全体（と講義資料）を前提に答えます。</div><div id="askbox"></div>`;
  mountChat($("#askbox"), subject, null);
}
function mountChat(box, subject, q) {
  const key = q ? q.id : "subj:" + subject;
  const hist = (S.chats[key] ||= []);
  const draw = () => {
    const others = q && S.online ? S.qa.filter((x) => x.qid === q.id && (!x.mine || x.shared) && !hist.some((m) => m.role === "user" && m.content === x.question)) : [];
    box.innerHTML = `<div class="card chat">
      ${others.length ? `<details class="qa"><summary class="small">この問題へのみんなの質問（${others.length}件）</summary>${others.map((x) =>
        `<div class="msg user"><div class="pre">${esc(x.question)}</div></div><div class="msg assistant"><div class="pre">${md(x.answer)}</div></div>`).join("")}</details>` : ""}
      ${hist.map((m, i) => `<div class="msg ${m.role}"><div class="pre">${m.role === "assistant" ? md(m.content) : esc(m.content)}</div>
        ${m.role === "assistant" && m.content && !m.pending ? `<div class="row end"><button class="ghost small" data-save="${i}">${m.saved ? "保存済み" : "補足に保存"}</button></div>` : ""}</div>`).join("")}
      <div class="row"><textarea id="askq" class="grow" rows="2" placeholder="${q ? "この問題について質問（例：選択肢cがなぜ誤りか）" : "質問を入力"}　Enterで送信／Shift+Enterで改行"></textarea>
      <button class="primary" id="send">送信</button></div></div>`;
    $("#send", box).onclick = send;
    $("#askq", box).onkeydown = (e) => { // Enter で送信（Shift+Enter は改行。日本語の変換確定の Enter は送信しない）
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); send(); }
    };
    box.querySelectorAll("[data-save]").forEach((b) => (b.onclick = () => saveSup(+b.dataset.save)));
  };
  const send = async () => {
    const text = $("#askq", box).value.trim();
    if (!text) return;
    hist.push({ role: "user", content: text });
    const ans = { role: "assistant", content: "", pending: true };
    hist.push(ans); draw();
    const node = box.querySelectorAll(".msg.assistant .pre");
    const out = node[node.length - 1];
    out.textContent = "考えています…";
    try {
      const r = await call("POST", "/api/ask", {
        subject, question: q ? { label: q.label, stem: q.stem, options: q.options, answer: q.answer, explanation: q.explanation } : null,
        messages: hist.filter((m) => !m.pending).map(({ role, content }) => ({ role, content })),
      }, true);
      const rd = r.body.getReader(), dec = new TextDecoder();
      for (;;) {
        const { done, value } = await rd.read();
        if (done) break;
        ans.content += dec.decode(value, { stream: true });
        out.innerHTML = md(ans.content);
      }
    } catch (e) { ans.content = "（エラー: " + e.message + "）"; }
    ans.pending = false; draw();
    if (ans.content && !ans.content.startsWith("（エラー")) { // 復習用の履歴に残す
      call("POST", "/api/qa", { subject, qid: q ? q.id : null, label: q ? q.label : "", unit: q ? q.unit : "", question: text, answer: ans.content })
        .then((r) => r.queued || S.qa.unshift({ id: r.id, subject, qid: q ? q.id : null, label: q ? q.label : "", unit: q ? q.unit : "", question: text, answer: ans.content, at: now(), mine: true, shared: true, archived: false }))
        .catch(() => {});
    }
    box.scrollIntoView({ block: "end" });
  };
  const saveSup = async (i) => {
    const m = hist[i]; if (m.saved) return;
    const question = hist[i - 1]?.content || "";
    try {
      const r = await call("POST", "/api/supplement", { subject, qid: q ? q.id : null, unit: q ? q.unit : "", title: question, body: m.content });
      m.saved = true; if (!r.queued) { await pullSups(); toast("補足に保存しました"); } draw();
    } catch (e) { toast("保存できません: " + e.message); }
  };
  draw();
  $("#askq", box).focus();
}



// ---------------------------------------------------------------- メモ（回答後の解説ページ。自分だけ）／選択肢ごとの参考スライド
const subjOfFile = (fid) => fileInfo(fid)?.subject;
const fileInfo = (fid) => {
  if (S.fileById) return S.fileById[fid] || null;
  for (const n of Object.keys(S.subjects)) { const f = (S.subjects[n].slides || []).find((x) => x.id === fid); if (f) return { ...f, subject: n, g: "slides", name: S.fnames?.[fid] || f.name, orig: f.name }; }
  return null;
};
function openSlideAt(fid, page, q) { // 科目をまたいでも、そのファイルのそのページを開く
  const sj = subjOfFile(fid); if (!sj) { toast("そのスライドは見つかりません（再取り込みで消えた可能性）"); return; }
  SV.g = fileInfo(fid).g || "slides";
  openSlides(sj, q && q.subject === sj ? q : null, false, fid, page);
}
// 選択肢ごとの参考スライド：手動の指定（全員共有）＞ publish 時の自動割当（全科目から）
function optSlide(q, oid) {
  const pin = S.optpins[q.id + "|" + oid];
  if (pin && fileInfo(pin.file)) return { fid: pin.file, page: pin.page, manual: true };
  const a = q.os?.[oid];
  if (a && fileInfo(a[0])) return { fid: a[0], page: a[1], manual: false };
  return null;
}
const isOX = (q) => (q.flags || []).includes("○×");
function optLabel(q, o) { // ボタンに出す短い話題（全文は title に）
  let t = isOX(q) ? q.stem : o.text;
  t = String(t || "").replace(/\s+/g, " ").replace(/^[（(]?[a-hA-Hａ-ｈ①-⑳\d][)）.．、\s]+/, "").trim();
  return t.length > 14 ? t.slice(0, 13) + "…" : t || o.id;
}
function drawOptBar() { // スライド欄の上段：代表の参考スライド＋選択肢ごとのボタン
  const bar = $("#sp-opts"); if (!bar) return;
  const q = SV.q || SV.optQ;
  const repBox = $("#sp-rep"); repBox.innerHTML = "";
  if (!q) { bar.hidden = true; return; }
  const s = S.session, inSess = S.view === "quiz" && s?.qs?.[s.i]?.id === q.id, answered = inSess && s.answered;
  if (inSess && !answered) { bar.hidden = true; return; } // 回答前は出さない（答えのネタばれ防止）
  const rep = slideCands(q.subject, q)[0];
  repBox.innerHTML = rep ? `<button class="chip small ${SV.fid === rep.fid && SV.page === rep.page ? "on" : ""}" data-osrep title="代表：この問題の代表の参考スライドを表示">代表</button>` : "";
  repBox.querySelector("[data-osrep]")?.addEventListener("click", () => { SV.target = null; SV.g = "slides"; openSlides(q.subject, q, false, rep.fid, rep.page); });
  if (!q.options?.length || isW(q)) { bar.hidden = true; return; }
  const opts = isOX(q) ? q.options.slice(0, 1) : q.options;
  bar.hidden = false;
  bar.innerHTML = `
    ${opts.map((o) => { const sl = optSlide(q, o.id), ok = answered && (q.answer || []).includes(o.id);
      const cur = sl && SV.fid === sl.fid && SV.page === sl.page;
      return `<button class="chip small osb ${cur ? "on" : ""} ${sl ? "" : "none"} ${SV.target?.opt === o.id ? "pick" : ""}" data-osb="${esc(o.id)}"
        title="${esc((isOX(q) ? q.stem : o.text).slice(0, 200))}${sl ? `\n→ ${esc(fileInfo(sl.fid)?.name || "")} p.${sl.page}${sl.manual ? "（手動）" : "（自動）"}` : "\n参考スライドなし（✎ で選べます）"}">${isOX(q) ? "" : `<b>${esc(o.id)}</b> `}${esc(optLabel(q, o))}${ok ? " ✓" : ""}</button>`; }).join("")}
    ${S.online ? `<button class="ghost small" id="osedit" title="選択肢の参考スライドを変更：押してから選択肢を選び、参考にするページで 📌">${SV.optEdit ? "✎ 変更中（選択肢を押す）" : "✎"}</button>` : ""}`;
  bar.querySelectorAll("[data-osb]").forEach((b) => (b.onclick = () => {
    const oid = b.dataset.osb;
    if (SV.optEdit) { SV.optEdit = false; SV.target = { opt: oid, q }; syncTarget(); toast(`選択肢 ${oid} の参考にするページを表示して「📌」を押してください（他の科目・🔍全科目検索からも選べます）`); drawOptBar(); return; }
    const sl = optSlide(q, oid);
    if (!sl) { toast("この選択肢の参考スライドはまだありません。✎ から選べます"); return; }
    const sj = subjOfFile(sl.fid); SV.g = fileInfo(sl.fid)?.g || "slides";
    SV.optQ = q; openSlides(sj, sj === q.subject ? q : null, false, sl.fid, sl.page); SV.optQ = q; drawOptBar();
  }));
  $("#osedit", bar) && ($("#osedit", bar).onclick = () => { SV.optEdit = !SV.optEdit; if (!SV.optEdit) { SV.target = null; syncTarget(); } drawOptBar(); });
}

// ---------------------------------------------------------------- メモ（投稿形式。既定で全員に共有＝匿名。自分専用にも切り替えられる）
async function pullMemoPosts() { S.mposts = (await call("GET", "/api/memoposts")).posts || []; await mergePendingMemos(); flushOutbox(); }
function refTitle(r) { // 引用・参照のタイトル（メモの題に使う）
  if (!r) return "";
  if (r.t === "memo") { const m = (S.mposts || []).find((y) => String(y.id) === String(r.id)); return m ? memoTitle(m) : r.title || ""; }
  if (r.t === "qa") { const x = (S.qa || []).find((y) => String(y.id) === String(r.id)); return x ? x.title || String(x.question || "").slice(0, 40) : r.title || ""; }
  return r.title || "";
}
const memoTitle = (m) => m.title || (m.body || "").replace(/^[#>*\-\s]+/, "").split("\n")[0].slice(0, 40) || "（参照のみのメモ）";
function memoCardHtml(m) {
  const d = new Date(m.updated || m.at).toLocaleDateString("ja-JP", { month: "numeric", day: "numeric" });
  return `<details class="qa memo-post${m.archived ? " arch" : ""}" data-mp="${m.id}" ${m._open ? "open" : ""}><summary><span class="muted small">${d}</span>
      ${m.mine ? (m.shared ? `<span class="tag">共有中</span>` : `<span class="tag gray">自分だけ</span>`) : `<span class="tag gray">みんな</span>`}
      ${m._pending ? `<span class="tag warn">未送信</span>` : ""} ${esc(memoTitle(m))}</summary>
    <div class="pre md" style="margin-top:6px">${md(m.body || "")}</div>
    ${memoImgsHtml(m.refs)}${linkCardsHtml(m.refs, m.mine ? "mine" : "view", m.id)}
    ${(m.refs || []).filter((r) => !isCardRef(r)).length ? `<div class="mrefs">${m.refs.map((r, i) => isCardRef(r) ? "" : `<button class="chip small" data-mref="${m.id}:${i}">${refIcon(r)} ${esc(r.title || r.t)}</button>`).join("")}</div>` : ""}
    ${m.mine ? `<div class="row end" style="gap:6px">
      <button class="ghost small" data-mpe="${m.id}">編集</button>
      <button class="ghost small" data-mps="${m.id}">${m.shared ? "自分だけにする" : "みんなに共有"}</button>
      <button class="ghost small" data-mpd="${m.id}">削除</button></div>` : ""}</details>`;
}
// ---------------------------------------------------------------- 送れなかったメモ・画像の保管（端末の IndexedDB）
// サーバーが上限・不調・オフラインで受け付けないときは、端末に保管して画面にはすぐ出し、あとで自動で送る
const canRetry = (e) => !e.status || e.status === 429 || e.status >= 500;
const OB = {
  db: null,
  async open() {
    if (this.db) return this.db;
    this.db = await new Promise((ok, ng) => { const r = indexedDB.open(SITE_NS + "mq-outbox", 1); r.onupgradeneeded = () => r.result.createObjectStore("items", { keyPath: "k" }); r.onsuccess = () => ok(r.result); r.onerror = () => ng(r.error); });
    return this.db;
  },
  async tx(mode, f) { const db = await this.open(); return new Promise((ok, ng) => { const t = db.transaction("items", mode), st = t.objectStore("items"); const r = f(st); t.oncomplete = () => ok(r?.result); t.onerror = () => ng(t.error); }); },
  put(x) { return this.tx("readwrite", (st) => st.put({ ...x, user: S.user })); },
  del(k) { return this.tx("readwrite", (st) => st.delete(k)); },
  async all() { return ((await this.tx("readonly", (st) => st.getAll())) || []).filter((x) => x.user === S.user).sort((a, b) => a.at - b.at); },
};
const isImgRef = (r) => r && r.t === "file" && /^image\//.test(r.type || "");
async function shrinkMemoImage(file) { // 長辺 1600px・JPEG にして軽くする（GIF・小さい画像はそのまま）
  if (!/^image\/(jpeg|png|webp|heic|heif)/.test(file.type) || file.size < 300 * 1024) return file;
  try {
    const bm = await createImageBitmap(file), k = Math.min(1, 1600 / Math.max(bm.width, bm.height));
    const c = document.createElement("canvas"); c.width = Math.round(bm.width * k); c.height = Math.round(bm.height * k);
    c.getContext("2d").drawImage(bm, 0, 0, c.width, c.height);
    const b = await new Promise((r) => c.toBlob(r, "image/jpeg", 0.85));
    return b && b.size < file.size ? new File([b], file.name.replace(/\.\w+$/, "") + ".jpg", { type: "image/jpeg" }) : file;
  } catch { return file; }
}
async function putQimg(f) {
  const r = await fetch(S.api + "/api/qimg", { method: "POST", body: f, headers: { "content-type": f.type, "x-access": S.access, "x-user": encodeURIComponent(S.user), "x-pin": S.pin || "" } });
  const j = await r.json().catch(() => ({})); if (!r.ok) throw Object.assign(new Error(j.error || r.status), { status: r.status });
  return j;
}
async function putMemoFile(f) {
  const r = await fetch(`${S.api}/api/memofile`, { method: "PUT", body: f, headers: { "x-access": S.access, "x-user": encodeURIComponent(S.user), "x-pin": S.pin || "", "x-name": encodeURIComponent(f.name), "content-type": f.type || "application/octet-stream" } });
  const j = await r.json().catch(() => ({})); if (!r.ok) throw Object.assign(new Error(j.error || r.status), { status: r.status });
  return j;
}
async function uploadMemoImage(file) { // → 参照（送れなければ端末に保管した「local:」の参照）。画像以外のファイルもこれで送る
  const f = /^image\//.test(file.type) ? await shrinkMemoImage(file) : file;
  if (f.size > 20 * 1048576) throw new Error(`${file.name} は 20MB を超えています`);
  try { if (!S.online) throw new TypeError("offline"); const j = await putMemoFile(f); return { t: "file", id: j.id, title: f.name, type: f.type || j.type }; }
  catch (e) {
    if (!canRetry(e)) throw e;
    const lid = Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
    await OB.put({ k: "img:" + lid, kind: "img", blob: f, name: f.name, type: f.type, at: Date.now() });
    (S.mimgUrl ||= {})["local:" + lid] = URL.createObjectURL(f);
    obNote(e);
    return { t: "file", id: "local:" + lid, title: f.name, type: f.type };
  }
}
// 送れなかった理由と、いつ送られるかを伝える
function obReason(e) {
  const m = String(e?.message || e || "");
  if (/D1|row write limit|rows? written/i.test(m)) return { kind: "limit", why: "サーバーのデータベース（D1）が、無料枠の「1日に書き込める量」の上限に達しています。" };
  if (/KV|limit exceeded|put\(\) limit/i.test(m)) return { kind: "limit", why: "サーバーの保存領域（KV）が、無料枠の「1日に書き込める回数」の上限に達しています。" };
  if (/offline|Failed to fetch|NetworkError|TypeError|Load failed/i.test(m) || (e && e.name === "TypeError")) return { kind: "net", why: "インターネットにつながっていないか、サーバーに届きません。" };
  return { kind: "other", why: `サーバーが一時的に受け付けていません（${m.slice(0, 120)}）。` };
}
const OB_WHEN = {
  limit: "上限は毎日 日本時間の朝9時（UTC 0時）に戻ります。9時以降にこのサイトを開くと自動で送られます（タイトル横の「⏳ 未送信」を押しても送れます）。",
  net: "つながったら自動で送ります（タイトル横の「⏳ 未送信」を押しても送れます）。",
  other: "少し時間をおいて自動で送り直します（タイトル横の「⏳ 未送信」を押しても送れます）。",
};
let obShown = {};
function obNote(e) {
  const r = obReason(e); S.obLast = r;
  const msg = `${r.why}変更はこの端末に保管して、画面には反映しました。${OB_WHEN[r.kind]}`;
  if (obShown[r.kind]) return setTimeout(() => toast("サーバーに送れないため端末に保管しました（" + (r.kind === "limit" ? "朝9時以降に自動で送ります" : "あとで自動で送ります") + "）"), 1200);
  obShown[r.kind] = true; // その理由での1回目は、きちんと読める形で出す
  setTimeout(() => {
    const d = dialog(`<h3>⏳ まだサーバーに送れていません</h3><p>${esc(msg)}</p>
      <p class="small muted">保管した変更は、この端末・このブラウザにだけあります。送られるまでは、ほかの人やほかの端末には見えません。ブラウザのデータ（履歴・サイトデータ）を消すと、送る前の変更も消えます。</p>
      <div class="row end"><button class="primary" id="ok">わかりました</button></div>`);
    $("#ok", d).onclick = () => d.close();
  }, 600);
}
async function memoImgUrl(id) { // メモの画像の表示用 URL
  S.mimgUrl ||= {};
  if (S.mimgUrl[id]) return S.mimgUrl[id];
  if (id.startsWith("local:")) { const x = (await OB.all()).find((y) => y.k === "img:" + id.slice(6) || y.k === "qimg:" + id.slice(6)); return x ? (S.mimgUrl[id] = URL.createObjectURL(x.blob)) : ""; }
  const res = await call("GET", "/api/memofile/" + id, null, true);
  return (S.mimgUrl[id] = URL.createObjectURL(await res.blob()));
}
const memoImgsHtml = (refs) => { const xs = (refs || []).filter(isImgRef); return xs.length ? `<div class="mimgs">${xs.map((r) => `<img class="mimg" data-mimg="${esc(r.id)}" alt="${esc(r.title || "")}" title="${esc(r.title || "")}${r.id.startsWith("local:") ? "（未送信）" : ""}">`).join("")}</div>` : ""; };
function hydrateImgs(box) {
  box.querySelectorAll("img[data-mimg]:not([src])").forEach(async (im) => {
    try { im.src = await memoImgUrl(im.dataset.mimg); } catch { im.alt = "（画像を読めません）"; }
    im.classList.toggle("pending", im.dataset.mimg.startsWith("local:"));
    im.onclick = () => window.open(im.src, "_blank");
  });
}
async function memoSaveOrQueue(op, payload, tempId) { // メモの保存。送れなければ端末に保管 → true（保管した）
  try { if (!S.online) throw new TypeError("offline"); return { r: await call(op, "/api/memopost", payload) }; }
  catch (e) {
    if (!canRetry(e)) throw e;
    await OB.put({ k: "memo:" + (op === "POST" ? tempId : payload.id), kind: "memo", op, payload, tempId, at: Date.now() });
    obNote(e); obUpdate();
    return { queued: true };
  }
}
async function queueApi(method, path, body, reason) { // 同じ相手への操作は最後のものだけ残す
  let who = body ? (body.qid || "") + "|" + (body.opt || body.g || "") + "|" + (body.fid || body.key || body.id || body.subject || "") : "";
  if (method === "POST" && /^\/api\/(qa|supplement|slidenote)/.test(path)) who += "|" + (body?.tmp || Date.now() + Math.random()); // 新規作成は1件ずつ別に
  const at = Date.now();
  await OB.put({ k: `api:${method} ${path}|${who}`, kind: "api", method, path, body, at });
  replayApi({ method, path, body, at }); // 画面にはすぐ反映
  obUpdate(); obNote(reason);
  return { ok: true, queued: true };
}
function replayApi(x) { // 保管中の操作を、サーバーから読み直したデータに重ねる（再読み込みしても反映が消えないように）
  const b = x.body || {}, path = x.path.split("?")[0], qs = new URLSearchParams(x.path.split("?")[1] || "");
  try {
    if (path === "/api/override") { if (x.method === "DELETE") revertLocal(qs.get("qid")); else applyOverride({ qid: b.qid, data: b.data, raw_hash: b.raw_hash }); }
    else if (path === "/api/slidepin") { if (b.file) S.pins[b.qid] = b; else delete S.pins[b.qid]; }
    else if (path === "/api/optpin") { if (b.file) S.optpins[b.qid + "|" + b.opt] = b; else delete S.optpins[b.qid + "|" + b.opt]; }
    else if (path === "/api/respin") { if (b.file) (S.rpins ||= {})[b.qid + "|" + b.g] = b; else delete S.rpins?.[b.qid + "|" + b.g]; }
    else if (path === "/api/qlink") { S.qlinks = (S.qlinks || []).filter((l) => !(l.qid === b.qid && l.subject === b.subject)); if (b.on) S.qlinks.push({ qid: b.qid, subject: b.subject }); }
    else if (path === "/api/fname") { S.fnames ||= {}; if (b.name) S.fnames[b.fid] = b.name; else delete S.fnames[b.fid]; }
    else if (path === "/api/resassign" && S.res) { S.res.assign ||= {}; if (b.subject === "") delete S.res.assign[b.key]; else S.res.assign[b.key] = b.subject; }
    else if (path === "/api/memopost") {
      const id = Number(b.id || qs.get("id")), m = (S.mposts || []).find((y) => y.id === id);
      if (x.method === "DELETE") S.mposts = (S.mposts || []).filter((y) => y.id !== id);
      else if (m) { for (const k of ["title", "body", "refs", "shared", "archived"]) if (b[k] !== undefined) m[k] = b[k]; m._pending = true; }
    }
    else if (path === "/api/slidenote") {
      const list = S.snotes?.[b.fid] || Object.values(S.snotes || {}).find((l) => l.some((n) => n.id === Number(b.id || qs.get("id"))));
      if (x.method === "POST") { if (S.snotes?.[b.fid] && !S.snotes[b.fid].some((n) => n.id === b.tmp)) S.snotes[b.fid].push({ ...b, id: b.tmp, mine: true, at: x.at }); }
      else if (list) { const id = Number(b.id || qs.get("id")), i = list.findIndex((n) => n.id === id); if (i >= 0) { if (x.method === "DELETE") list.splice(i, 1); else Object.assign(list[i], b); } }
      if (SV.open) redrawNotes();
    }
    else if (path === "/api/gloss") {
      const id = b.id || qs.get("id"); S.gloss ||= [];
      const i = S.gloss.findIndex((g) => g.id === id);
      if (x.method === "DELETE") { if (i >= 0) S.gloss[i] = { ...S.gloss[i], deleted: true, _pending: true }; }
      else { const e = { ...(i >= 0 ? S.gloss[i] : {}), ...b, deleted: false, src: "user", _pending: true }; if (i >= 0) S.gloss[i] = e; else S.gloss.push(e); }
      glossChanged();
    }
    else if (path === "/api/qa" && x.method === "POST") { const id = -(x.at || Date.now()); if (!(S.qa || []).some((y) => y.id === id)) (S.qa ||= []).unshift({ ...b, id, at: x.at || Date.now(), mine: true, shared: true, archived: false, _pending: true }); }
    else if (path === "/api/qa") {
      const id = Number(b.id || qs.get("id"));
      if (x.method === "DELETE") S.qa = (S.qa || []).filter((y) => y.id !== id);
      else { const a = (S.qa || []).find((y) => y.id === id); if (a) for (const k of ["title", "shared", "archived"]) if (b[k] !== undefined) a[k] = b[k]; }
    }
    else if (path === "/api/supplement" && x.method === "DELETE") S.sups = (S.sups || []).filter((y) => String(y.id) !== qs.get("id"));
    else if (path === "/api/supplement" && x.method === "POST") { const id = -(x.at || Date.now()); if (!(S.sups || []).some((y) => y.id === id)) (S.sups ||= []).unshift({ ...b, id, user: S.user, at: x.at || Date.now(), _pending: true }); }
  } catch (e) { console.warn("replay", e); }
}
async function replayQueued() { try { for (const x of await OB.all()) if (x.kind === "api") replayApi(x); } catch {} obUpdate(); }
async function obUpdate() { // タイトルの横に未送信の件数
  let n = 0; try { n = (await OB.all()).length; } catch {}
  let el = $("#obcount");
  if (!el) { el = document.createElement("button"); el.id = "obcount"; el.className = "ghost small"; el.title = "サーバーに送れていない変更（送れるようになったら自動で送ります。押すと今すぐ試します）"; el.onclick = () => flushOutbox(true); $("#title").after(el); }
  el.hidden = !n; el.textContent = `⏳ 未送信 ${n}`;
  if (S.obLast) el.title = S.obLast.why + OB_WHEN[S.obLast.kind];
}
let obBusy = false;
async function flushOutbox(manual) { // 保管しておいた画像 → メモ → そのほかの操作の順に送る。送れなければ次の機会に
  if (obBusy || !S.user || !S.api) return; obBusy = true;
  let sent = 0;
  try {
    for (const x of [...(await OB.all()).filter((y) => y.kind === "img" || y.kind === "qimg"), ...[0].map(() => null)]) {
      if (x === null) { // 画像を送り終えたら、差し替え済みのメモを読み直して送る
        for (const y of (await OB.all()).filter((z) => z.kind === "memo")) {
          if (y.payload.refs?.some((r) => String(r.id).startsWith("local:"))) continue;
          const r = await call(y.op, "/api/memopost", y.payload);
          const m = (S.mposts || []).find((z) => z.id === (y.op === "POST" ? y.tempId : y.payload.id));
          if (m) { if (y.op === "POST") m.id = r.id; delete m._pending; }
          await OB.del(y.k); sent++;
        }
        for (const y of (await OB.all()).filter((z) => z.kind === "api")) { // そのほかの操作（古い順）
          try {
            const res_ = await call(y.method, y.path, y.body, false, { noQueue: true });
            if (y.path === "/api/slidenote" && y.method === "POST" && res_.id) { const n = (S.snotes?.[y.body.fid] || []).find((z) => z.id === y.body.tmp); if (n) { n.id = res_.id; if (SV.open) redrawNotes(); } }
          }
          catch (e) { if (canRetry(e)) throw e; toast(`送れなかった変更を取り消しました（${y.path}）: ${e.message}`); }
          await OB.del(y.k); sent++;
        }
        continue;
      }
      if (x.kind === "qimg") { // 問題の図 → 送れたら、保管中の「手で直す」の内容と画面の ID を差し替える
        const lid = "local:" + x.k.slice(5), j = await putQimg(new File([x.blob], "fig", { type: x.type }));
        const fixImgs = (imgs) => { let ch = false; (imgs || []).forEach((im) => { if (im.id === lid) { im.id = j.id; ch = true; } }); return ch; };
        for (const y of await OB.all()) if (y.kind === "api" && fixImgs(y.body?.data?.images)) await OB.put(y);
        for (const q of Object.values(S.byId)) fixImgs(q.images);
        Object.values(S.ovs || {}).forEach((o) => fixImgs(o?.images));
        await OB.del(x.k); sent++;
        continue;
      }
      if (x.kind === "img") {
        const lid = "local:" + x.k.slice(4);
        const j = await putMemoFile(new File([x.blob], x.name, { type: x.type }));
        const fix = (refs) => { let ch = false; (refs || []).forEach((r) => { if (r.id === lid) { r.id = j.id; ch = true; } }); return ch; };
        for (const y of await OB.all()) if (y.kind === "memo" && fix(y.payload.refs)) await OB.put(y);
        for (const m of S.mposts || []) if (m.mine && fix(m.refs) && m.id > 0) await call("PUT", "/api/memopost", { id: m.id, refs: m.refs });
        S.mimgUrl && (S.mimgUrl[j.id] = S.mimgUrl[lid]);
        await OB.del(x.k); sent++;
      } else if (x.kind === "memo") {
        if (x.payload.refs?.some((r) => String(r.id).startsWith("local:"))) continue; // 画像がまだ
        const r = await call(x.op, "/api/memopost", x.payload);
        const m = (S.mposts || []).find((y) => y.id === (x.op === "POST" ? x.tempId : x.payload.id));
        if (m) { if (x.op === "POST") m.id = r.id; delete m._pending; }
        await OB.del(x.k); sent++;
      }
    }
  } catch (e) { const r = obReason(e); S.obLast = r; if (manual) toast("まだ送れません。" + r.why + (r.kind === "limit" ? "朝9時以降にもう一度お試しください。" : "")); }
  finally { obBusy = false; obUpdate(); }
  if (sent) { toast(`保管していた変更を ${sent} 件サーバーに送りました`); if (S.view === "quiz") try { renderQuestion(); } catch {} }
}
async function mergePendingMemos() { // サーバーから読み直したあとも、未送信のメモを表示に残す
  try {
    for (const x of await OB.all()) {
      if (x.kind !== "memo") continue;
      const p = x.payload, id = x.op === "POST" ? x.tempId : p.id, m = (S.mposts || []).find((y) => y.id === id);
      if (m) Object.assign(m, { title: p.title ?? m.title, body: p.body ?? m.body, refs: p.refs ?? m.refs, shared: p.shared ?? m.shared, _pending: true });
      else if (x.op === "POST") (S.mposts ||= []).unshift({ id, qid: p.qid, subject: p.subject, title: p.title || "", body: p.body || "", refs: p.refs || [], shared: p.shared, mine: true, at: x.at, updated: x.at, _pending: true });
    }
  } catch {}
}
setInterval(() => flushOutbox(), 60000);
window.addEventListener("online", () => flushOutbox());

const refIcon = (r) => ({ slide: "📎", qa: "💬", memo: "📝", sup: "🤖", file: "📄", link: "🔗" })[r.t] || "📎";
// ---------------------------------------------------------------- メモのリンク（画像のあるページはサムネイル付き）
const isLinkRef = (r) => r && r.t === "link";
const isCardRef = (r) => isImgRef(r) || isLinkRef(r); // チップではなく、絵・カードで出すもの
async function makeLinkRef(raw) {
  let u = String(raw || "").trim(); if (!u) return null;
  if (!/^https?:\/\//i.test(u)) u = "https://" + u;
  try { u = new URL(u).href; } catch { throw new Error("URL が正しくありません"); }
  let info = {};
  try { info = await call("GET", "/api/linkinfo?url=" + encodeURIComponent(u)); } catch (e) { /* 読めなくてもリンクとしては残す */ }
  const host = new URL(u).hostname.replace(/^www\./, "");
  return { t: "link", id: u, url: u, title: info.title || decodeURIComponent(u.replace(/^https?:\/\/(www\.)?/, "")).slice(0, 120), thumb: info.thumb || "", site: info.site || host };
}
function linkCardsHtml(refs, mode, mid) { // mode: "view"（自分のメモなら画像を外せる） / "edit"
  const xs = (refs || []).map((r, i) => [r, i]).filter(([r]) => isLinkRef(r));
  if (!xs.length) return "";
  return `<div class="mlinks">${xs.map(([r, i]) => `<div class="mlink">
    <a href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">
      ${r.thumb ? `<img src="${esc(r.thumb)}" referrerpolicy="no-referrer" loading="lazy" alt="" onerror="this.remove()">` : ""}
      <span class="mlt"><span class="mltt">${esc(r.title || r.url)}</span><span class="small muted">🔗 ${esc(r.site || "")}</span></span></a>
    ${mode === "edit" ? `<span class="row" style="gap:4px">${r.thumb ? `<button class="ghost small" data-elt="${i}" title="サムネイルを消して、リンクだけにする">画像を外す</button>` : ""}<button class="ghost small" data-erx="${i}" title="外す">✕</button></span>`
      : mode === "mine" && r.thumb ? `<button class="ghost small" data-mlt="${mid}:${i}" title="サムネイルを消して、リンクだけにする">画像を外す</button>` : ""}</div>`).join("")}</div>`;
}
function mountMemo(box, q) {
  let edit = null; // { id?, title, body, refs, shared }
  const posts = () => (S.mposts || []).filter((m) => m.qid === q.id);
  const draw = () => {
    const ps = posts();
    box.innerHTML = `<div class="card memo"><div class="row"><b class="grow">メモ</b>${edit ? "" : `<button class="small" id="mnew">＋ メモを書く</button>`}</div>
      ${ps.length ? ps.map(memoCardHtml).join("") : edit ? "" : `<p class="small muted">この問題のメモはまだありません。メモは既定でみんなに共有されます（名前は出ません）。</p>`}
      ${edit ? `<div class="medit">
        <input id="mtitle" placeholder="タイトル（なければ本文の冒頭がタイトルになります）" value="${esc(edit.title || "")}">
        <textarea id="mtext" rows="5" placeholder="本文（Markdown も使えます：# 見出し、- 箇条書き、**太字**、表 など）">${esc(edit.body || "")}</textarea>
        <div class="mimgs">${edit.refs.map((r, i) => isImgRef(r) ? `<span class="mref"><img class="mimg" data-mimg="${esc(r.id)}" alt="${esc(r.title || "")}"><button class="ghost small" data-erx="${i}" title="外す">✕</button></span>` : "").join("")}</div>
        ${linkCardsHtml(edit.refs, "edit")}
        <div class="mrefs">${edit.refs.map((r, i) => isCardRef(r) ? "" : `<span class="mref"><button class="chip small" data-erf="${i}">${refIcon(r)} ${esc(r.title || r.t)}</button><button class="ghost small" data-erx="${i}" title="外す">✕</button></span>`).join("")}</div>
        <div class="row" style="flex-wrap:wrap;gap:6px"><label class="small button" id="mimgl" title="端末の写真・画像を追加（文字欄への貼り付けでも追加できます）">🖼 画像を追加<input type="file" id="mimgf" accept="image/*" multiple hidden></label><button class="small" id="mlink" title="ウェブページのリンク（Wikimedia Commons など画像のあるページはサムネイル付き）。文字欄に URL を貼っても追加できます">🔗 リンク</button><button class="small" id="madd">＋ 引用・参照・ファイル</button>
          <label class="small"><input type="checkbox" id="mshared" ${edit.shared ? "checked" : ""}> みんなに共有（匿名）</label><span class="grow"></span>
          <button class="small" id="mcancel">やめる</button><button class="primary small" id="msave">保存</button></div></div>` : ""}</div>`;
    hydrateImgs(box);
    const keep = () => { if (!edit) return; edit.title = $("#mtitle", box).value; edit.body = $("#mtext", box).value; edit.shared = $("#mshared", box).checked; };
    $("#mnew", box) && ($("#mnew", box).onclick = () => { edit = { title: "", body: "", refs: [], shared: true }; draw(); $("#mtext", box).focus(); });
    box.querySelectorAll("details[data-mp]").forEach((d) => (d.ontoggle = () => { const m = S.mposts.find((x) => x.id === +d.dataset.mp); if (m) m._open = d.open; }));
    box.querySelectorAll("[data-mref]").forEach((b) => (b.onclick = () => { const [id, i] = b.dataset.mref.split(":"); showRef(S.mposts.find((x) => x.id === +id)?.refs[+i], q); }));
    box.querySelectorAll("[data-mlt]").forEach((b) => (b.onclick = async () => {
      const [id, i] = b.dataset.mlt.split(":"), m = S.mposts.find((x) => x.id === +id); if (!m) return;
      const refs = m.refs.map((r, j) => (j === +i ? { ...r, thumb: "" } : r));
      try {
        if (m.id < 0) { const it = (await OB.all()).find((y) => y.k === "memo:" + m.id); if (it) { it.payload.refs = refs; await OB.put(it); } }
        else { const res = await memoSaveOrQueue("PUT", { id: m.id, refs }); if (res.queued) m._pending = true; }
        m.refs = refs; draw(); toast("サムネイルを外して、リンクだけにしました");
      } catch (e) { toast("変更できません: " + e.message); }
    }));
    box.querySelectorAll("[data-mpe]").forEach((b) => (b.onclick = () => { const m = S.mposts.find((x) => x.id === +b.dataset.mpe); edit = { id: m.id, title: m.title || "", body: m.body || "", refs: [...(m.refs || [])], shared: m.shared }; draw(); }));
    box.querySelectorAll("[data-mps]").forEach((b) => (b.onclick = async () => {
      const m = S.mposts.find((x) => x.id === +b.dataset.mps);
      if (m.id < 0) { m.shared = !m.shared; const it = (await OB.all()).find((y) => y.k === "memo:" + m.id); if (it) { it.payload.shared = m.shared; await OB.put(it); } return draw(); }
      try { await call("PUT", "/api/memopost", { id: m.id, shared: !m.shared }); m.shared = !m.shared; toast(m.shared ? "みんなに共有しました（匿名）" : "自分だけのメモにしました"); draw(); } catch (e) { toast("変更できません: " + e.message); }
    }));
    box.querySelectorAll("[data-mpd]").forEach((b) => (b.onclick = async () => {
      if (!confirm("このメモを削除しますか？")) return;
      if (+b.dataset.mpd < 0) { await OB.del("memo:" + b.dataset.mpd); S.mposts = S.mposts.filter((x) => x.id !== +b.dataset.mpd); return draw(); } // 未送信のメモ
      try { await call("DELETE", "/api/memopost?id=" + b.dataset.mpd); S.mposts = S.mposts.filter((x) => x.id !== +b.dataset.mpd); draw(); } catch (e) { toast("削除できません: " + e.message); }
    }));
    if (!edit) return;
    box.querySelectorAll("[data-erx]").forEach((b) => (b.onclick = () => { keep(); edit.refs.splice(+b.dataset.erx, 1); draw(); }));
    box.querySelectorAll("[data-erf]").forEach((b) => (b.onclick = () => showRef(edit.refs[+b.dataset.erf], q)));
    const addImgs = async (files) => {
      keep();
      for (const f of files) {
        if (!/^image\//.test(f.type)) continue;
        try { toast("画像を追加中…"); edit.refs.push(await uploadMemoImage(f)); } catch (e) { toast("追加できません: " + e.message); }
      }
      draw(); hydrateImgs(box);
    };
    $("#mimgf", box).onchange = (e) => addImgs([...e.target.files]);
    const addLink = async (u) => {
      keep(); toast("リンクの情報を読んでいます…");
      try {
        const r = await makeLinkRef(u); if (!r) return;
        if (edit.refs.some((x) => isLinkRef(x) && x.url === r.url)) return toast("同じリンクがもうあります");
        edit.refs.push(r); draw(); toast(r.thumb ? "リンクを追加しました（サムネイル付き）" : "リンクを追加しました");
      } catch (e) { toast("追加できません: " + e.message); }
    };
    $("#mtext", box).onpaste = (e) => {
      const fs = [...(e.clipboardData?.files || [])].filter((f) => /^image\//.test(f.type));
      if (fs.length) { e.preventDefault(); return addImgs(fs); }
      const t = (e.clipboardData?.getData("text") || "").trim(); // URL だけを貼ったらリンクとして追加
      if (/^https?:\/\/\S+$/.test(t)) { e.preventDefault(); addLink(t); }
    };
    $("#mlink", box).onclick = () => {
      const d = dialog(`<h3>リンクを追加</h3><p class="small muted">画像のあるページ（Wikimedia Commons・Wikipedia など）はサムネイルが付きます。要らなければあとで「画像を外す」でリンクだけにできます。</p>
        <input id="lu" placeholder="https://commons.wikimedia.org/wiki/File:..." style="width:100%"><div class="row end" style="margin-top:8px;gap:6px"><button id="lc">やめる</button><button class="primary" id="lok">追加</button></div>`);
      $("#lc", d).onclick = () => d.close();
      $("#lok", d).onclick = () => { const u = $("#lu", d).value; d.close(); addLink(u); };
      $("#lu", d).onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) $("#lok", d).click(); };
      $("#lu", d).focus();
    };
    box.querySelectorAll("[data-elt]").forEach((b) => (b.onclick = () => { keep(); edit.refs[+b.dataset.elt].thumb = ""; draw(); }));
    $("#madd", box).onclick = () => { keep(); addRef(q, (r) => { if (!edit.refs.some((x) => x.t === r.t && x.id === r.id && x.file === r.file && x.page === r.page)) edit.refs.push(r); if (!edit.title.trim() && !edit.body.trim() && (r.t === "memo" || r.t === "qa")) edit.title = refTitle(r); draw(); }, edit.id); };
    $("#mcancel", box).onclick = () => { edit = null; draw(); };
    $("#msave", box).onclick = async () => {
      keep();
      if (!edit.body.trim() && !edit.refs.length) return toast("メモが空です");
      if (!edit.title.trim() && !edit.body.trim()) edit.title = edit.refs.map(refTitle).find(Boolean) || ""; // 引用だけのメモは、引用元のタイトルを使う
      try {
        // 画像が端末に保管中のときや、サーバーが受け付けないときは、メモも端末に保管して後で送る
        const localImg = edit.refs.some((r) => String(r.id).startsWith("local:"));
        let res;
        if (edit.id && edit.id > 0) {
          const pl_ = { id: edit.id, title: edit.title, body: edit.body, refs: edit.refs, shared: edit.shared };
          res = localImg ? (await OB.put({ k: "memo:" + edit.id, kind: "memo", op: "PUT", payload: pl_, at: Date.now() }), { queued: true }) : await memoSaveOrQueue("PUT", pl_);
          Object.assign(S.mposts.find((x) => x.id === edit.id), { title: edit.title.trim(), body: edit.body, refs: edit.refs, shared: edit.shared, updated: now(), _pending: !!res.queued });
        } else {
          const tempId = edit.id || -Date.now(), pl_ = { qid: q.id, subject: q.subject, title: edit.title, body: edit.body, refs: edit.refs, shared: edit.shared };
          res = localImg ? (await OB.put({ k: "memo:" + tempId, kind: "memo", op: "POST", payload: pl_, tempId, at: Date.now() }), { queued: true }) : await memoSaveOrQueue("POST", pl_, tempId);
          S.mposts = (S.mposts || []).filter((x) => x.id !== tempId);
          S.mposts.unshift({ id: res.queued ? tempId : res.r.id, qid: q.id, subject: q.subject, title: edit.title.trim(), body: edit.body, refs: edit.refs, shared: edit.shared, mine: true, at: now(), updated: now(), _open: true, _pending: !!res.queued });
        }
        edit = null; draw(); if (!res.queued) toast("メモを保存しました");
        if (res.queued) flushOutbox();
      } catch (e) { toast("保存できません: " + e.message); }
    };
  };
  draw();
}
async function openMemoFile(r) { // 認証つきで取ってきて、新しいタブで開く（開けない形式はダウンロード）
  if (String(r.id).startsWith("local:")) { const u = await memoImgUrl(r.id); if (!u) return toast("この端末に保管したファイルが見つかりません"); const a = document.createElement("a"); a.href = u; a.target = "_blank"; a.download = r.title || "file"; return a.click(); }
  try {
    const res = await call("GET", "/api/memofile/" + r.id, null, true);
    const blob = new Blob([await res.arrayBuffer()], { type: res.headers.get("content-type") || r.type || "application/octet-stream" });
    const u = URL.createObjectURL(blob), a = document.createElement("a");
    a.href = u; a.target = "_blank"; if (!/^(image\/|application\/pdf|text\/)/.test(blob.type)) a.download = r.title || "file"; a.click();
    setTimeout(() => URL.revokeObjectURL(u), 60000);
  } catch (e) { toast("開けません: " + e.message); }
}
function showRef(r, q) {
  if (!r) return;
  if (r.t === "slide") return openSlideAt(r.file, r.page, q);
  if (r.t === "file") return openMemoFile(r);
  let title = r.title, body = "";
  if (r.t === "qa") { const x = S.qa.find((y) => String(y.id) === String(r.id)); if (!x) return toast("その質問は見つかりません（削除された可能性）"); title = x.title || x.question; body = `<div class="small muted">質問: ${esc(x.question)}</div><div class="pre">${md(x.answer)}</div>`; }
  else if (r.t === "memo") { const m = (S.mposts || []).find((y) => String(y.id) === String(r.id)); if (!m) return toast("そのメモは見つかりません（削除・非共有の可能性）"); title = memoTitle(m); body = `<div class="pre md">${md(m.body || "")}</div>`; }
  else { const x = S.sups.find((y) => String(y.id) === String(r.id)); if (!x) return toast("見つかりません"); body = `<div class="pre">${md(x.body)}</div>`; }
  const d = dialog(`<div class="row"><b class="grow">${esc(title)}</b><button class="ghost" id="rx">閉じる</button></div>${body}`);
  $("#rx", d).onclick = () => d.close();
}
function addRef(q, add, selfId) {
  const subjects = Object.keys(S.subjects).filter((n) => (S.subjects[n].slides || []).length);
  const d = dialog(`<div class="row"><b class="grow">引用・参照を追加</b><button class="ghost" id="ax">閉じる</button></div>
    <div class="chips"><button class="chip on" data-t="slide">スライド・資料</button><button class="chip" data-t="file">ファイルを添付</button><button class="chip" data-t="qa">AIの説明</button><button class="chip" data-t="memo">ほかのメモ</button></div><div id="abody"></div>`);
  $("#ax", d).onclick = () => d.close();
  const body = $("#abody", d);
  const tabs = {
    slide() {
      const sj0 = SV.open && SV.subject ? SV.subject : (subjects.includes(q.subject) ? q.subject : subjects[0]);
      body.innerHTML = subjects.length ? `${SV.open && SV.fid ? `<p><button id="acur" class="primary small">いま表示中の ${pl(SV.fid, SV.page)} を追加</button></p>` : ""}
        <label class="field">科目</label><select id="asj">${subjects.map((n) => `<option ${n === sj0 ? "selected" : ""}>${esc(n)}</option>`).join("")}</select>
        <label class="field">ファイル（スライド・参考資料・追加データ）</label><select id="afl"></select>
        <label class="field">ページ</label><input id="apg" inputmode="numeric" value="1" style="width:5em"> <button id="aok" class="small">追加</button>
        <label class="field">または全科目から文字で探す</label><div class="row"><input id="asq" class="grow" placeholder="例: ネフローゼ 低アルブミン"><button class="small" id="asgo">検索</button></div><div class="glist" id="ashits"></div>`
        : `<p class="muted small">スライド・資料がありません</p>`;
      if (!subjects.length) return;
      const fill = () => { $("#afl", d).innerHTML = (S.subjects[$("#asj", d).value].slides || []).map((f) => `<option value="${f.id}">${f.ref ? "［資料］" : ""}${esc((f.lec ? f.lec + " " : "") + f.name)}（${f.pages}p）</option>`).join(""); };
      $("#asj", d).onchange = fill; fill();
      $("#acur", d) && ($("#acur", d).onclick = () => { const f = fileInfo(SV.fid); add({ t: "slide", id: SV.fid, file: SV.fid, page: SV.page, subject: f.subject, title: fileTitle(f, SV.page) }); d.close(); });
      $("#aok", d).onclick = () => { const f = fileInfo($("#afl", d).value); if (!f) return; const pg = Math.max(1, Math.min(f.pages, parseInt($("#apg", d).value, 10) || 1));
        add({ t: "slide", id: f.id, file: f.id, page: pg, subject: f.subject, title: fileTitle(f, pg) }); d.close(); };
      const go = async () => {
        const hs = await searchAllSlides($("#asq", d).value);
        $("#ashits", d).innerHTML = hs.map((h, i) => `<button class="gitem" data-sh="${i}"><span class="gnum">${esc(h.subject)}</span><span class="small grow">${esc(fileTitle(fileInfo(h.f) || { name: "?" }, h.p))}<br><span class="muted">${esc(h.s)}</span></span></button>`).join("") || `<p class="muted small">見つかりません</p>`;
        $("#ashits", d).querySelectorAll("[data-sh]").forEach((b) => (b.onclick = () => { const h = hs[+b.dataset.sh], f = fileInfo(h.f); add({ t: "slide", id: h.f, file: h.f, page: h.p, subject: h.subject, title: fileTitle(f, h.p) }); d.close(); }));
      };
      $("#asgo", d).onclick = go; $("#asq", d).onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) go(); };
    },
    file() {
      body.innerHTML = `<p class="small muted">画像・PDF・Word・Excel など（1つ 20MB まで）。メモを見た人が開けます。</p><input type="file" id="aff" multiple><div class="row"><button class="primary small" id="afu">添付する</button><span class="small muted" id="afs"></span></div>`;
      $("#afu", d).onclick = async () => {
        const fs = [...$("#aff", d).files]; if (!fs.length) return toast("ファイルを選んでください");
        for (const f of fs) {
          if (f.size > 20 * 1048576) { toast(`${f.name} は 20MB を超えています`); continue; }
          $("#afs", d).textContent = "送信中: " + f.name;
          try { add(await uploadMemoImage(f)); } // 送れなければ端末に保管（あとで送る）
          catch (e) { toast("添付できません: " + e.message); }
        }
        d.close();
      };
    },
    qa() {
      body.innerHTML = `<input id="aq" placeholder="質問・回答を検索" style="margin:8px 0"><div class="glist" id="alist"></div>`;
      const list = () => { const f = $("#aq", d).value.trim().toLowerCase();
        const xs = S.qa.filter((x) => !f || (x.question + x.answer + (x.title || "")).toLowerCase().includes(f)).slice(0, 80);
        $("#alist", d).innerHTML = xs.map((x) => `<button class="gitem" data-qi="${x.id}"><span class="gnum">${esc(x.subject)}</span><span class="small grow">${esc(x.title || x.question.slice(0, 60))}</span></button>`).join("") || `<p class="muted small">該当なし</p>`;
        $("#alist", d).querySelectorAll("[data-qi]").forEach((b) => (b.onclick = () => { const x = S.qa.find((y) => String(y.id) === b.dataset.qi); add({ t: "qa", id: String(x.id), subject: x.subject, title: x.title || x.question.slice(0, 40) }); d.close(); })); };
      $("#aq", d).oninput = list; list();
    },
    memo() {
      body.innerHTML = `<input id="amq" placeholder="メモを検索" style="margin:8px 0"><div class="glist" id="amlist"></div>`;
      const list = () => { const f = $("#amq", d).value.trim().toLowerCase();
        const xs = (S.mposts || []).filter((m) => m.id !== selfId && (!f || (memoTitle(m) + m.body).toLowerCase().includes(f))).slice(0, 80);
        $("#amlist", d).innerHTML = xs.map((m) => `<button class="gitem" data-mi="${m.id}"><span class="gnum">${esc(m.subject || "")}</span><span class="small grow">${esc((S.byId[m.qid]?.label || "") + " " + memoTitle(m))}</span></button>`).join("") || `<p class="muted small">ほかのメモがまだありません</p>`;
        $("#amlist", d).querySelectorAll("[data-mi]").forEach((b) => (b.onclick = () => { const m = S.mposts.find((x) => x.id === +b.dataset.mi); add({ t: "memo", id: String(m.id), subject: m.subject, title: memoTitle(m) }); d.close(); })); };
      $("#amq", d).oninput = list; list();
    },
  };
  d.querySelectorAll("[data-t]").forEach((b) => (b.onclick = () => { d.querySelectorAll("[data-t]").forEach((x) => x.classList.toggle("on", x === b)); tabs[b.dataset.t](); }));
  tabs.slide();
}
async function searchAllSlides(text) { // 全科目のスライド・資料の文字から探す（Worker 側で検索）
  const q = String(text || "").trim(); if (q.length < 2) return [];
  // 失敗を「見つかりません」と区別する（エラーは画面に出す）
  try { return ((await call("GET", "/api/slidesearch?q=" + encodeURIComponent(q))).hits || []).filter((h) => fileInfo(h.f)); }
  catch (e) { toast("全科目検索に失敗しました: " + e.message); return []; }
}

// ---------------------------------------------------------------- AIの回答（保存済み）カード：科目ページの一覧と、回答後の問題ページで共通
function qaCardHtml(x, tab) {
  const d = new Date(x.at).toLocaleDateString("ja-JP", { month: "numeric", day: "numeric" });
  const hasQ = x.qid && S.byId[x.qid];
  return `<details class="qa${x.archived ? " arch" : ""}"><summary><span class="muted small">${d}${x.label ? " ・" + esc(x.label) : ""}</span>
      ${x.mine ? (tab === "all" ? `<span class="tag">自分</span>` : x.shared ? `<span class="tag">共有中</span>` : `<span class="tag gray">非共有</span>`) : ""}${x.archived ? `<span class="tag gray">アーカイブ</span>` : ""}
      ${esc(x.title || (x.question.length > 70 ? x.question.slice(0, 70) + "…" : x.question))}</summary>
      <div class="small muted" style="margin-top:6px">質問: ${esc(x.question)}</div><div class="pre" style="margin-top:6px">${md(x.answer)}</div>
      <div class="row end" style="gap:6px;flex-wrap:wrap">
        ${hasQ && tab !== "q" ? `<button class="ghost small" data-qaopen="${esc(x.qid)}">この問題を開く ›</button>` : ""}
        ${x.mine ? `<button class="ghost small" data-qatitle="${x.id}">タイトルを付ける・変更</button>
        <button class="ghost small" data-qaset="${x.id}" data-f="shared" data-v="${!x.shared}">${x.shared ? "共有解除" : "共有する"}</button>
        <button class="ghost small" data-qaset="${x.id}" data-f="archived" data-v="${!x.archived}">${x.archived ? "アーカイブから戻す" : "アーカイブ（非表示）"}</button>
        <button class="ghost small" data-qadel="${x.id}">削除</button>` : ""}</div></details>`;
}
function bindQaCards(box, redraw) {
  box.querySelectorAll("[data-qaopen]").forEach((b) => (b.onclick = () => openQuestion(b.dataset.qaopen)));
  box.querySelectorAll("[data-qaset]").forEach((b) => (b.onclick = async () => {
    const id = +b.dataset.qaset, fld = b.dataset.f, v = b.dataset.v === "true";
    try {
      await call("PUT", "/api/qa", { id, [fld]: v });
      const x = S.qa.find((y) => y.id === id); if (x) x[fld] = v;
      toast(fld === "shared" ? (v ? "みんなに共有しました（匿名）" : "共有を解除しました") : (v ? "アーカイブしました" : "アーカイブから戻しました"));
      redraw();
    } catch (e) { toast("変更できません: " + e.message); }
  }));
  box.querySelectorAll("[data-qatitle]").forEach((b) => (b.onclick = async () => {
    const id = +b.dataset.qatitle, x = S.qa.find((y) => y.id === id); if (!x) return;
    const v = prompt("このカードのタイトル（空にすると質問文の先頭を表示）", x.title || ""); if (v === null) return;
    try { await call("PUT", "/api/qa", { id, title: v }); x.title = v.trim().slice(0, 100); redraw(); } catch (e) { toast("変更できません: " + e.message); }
  }));
  box.querySelectorAll("[data-qadel]").forEach((b) => (b.onclick = async () => {
    if (!confirm("この質問を削除しますか？（共有分からも消えます）")) return;
    try { await call("DELETE", "/api/qa?id=" + b.dataset.qadel); S.qa = S.qa.filter((x) => String(x.id) !== b.dataset.qadel); redraw(); }
    catch (e) { toast("削除できません: " + e.message); }
  }));
}
// ---------------------------------------------------------------- スライド → 関連付けられた問題の一覧
function slideQs(fid, page) { // page が null ならファイル全体。→ { rep: [{q, why, page}], opt: [...] }
  const hit = (f, p) => f === fid && (page == null || +p === +page);
  const rep = [], opt = [], seen = new Set();
  for (const q of Object.values(S.byId)) {
    if (!ruleOk(q)) continue;
    let r = null;
    const pin = S.pins[q.id];
    if (pin && hit(pin.file, pin.page)) r = { why: "📌", page: pin.page };
    for (const [k, v] of Object.entries(S.rpins || {})) if (!r && k.startsWith(q.id + "|") && hit(v.file, v.page)) r = { why: "📌", page: v.page };
    if (!r) for (const [fi, p] of q.sl || []) {
      const f_ = typeof fi === "string" ? fi : S.subjects[q.subject]?.slides?.[fi]?.id;
      if (hit(f_, p)) { r = { why: "", page: p }; break; }
    }
    if (!r) for (const l of Object.values(q.rs || {})) { const x = l.find(([f_, p]) => hit(f_, p)); if (x) { r = { why: "", page: x[1] }; break; } }
    if (r) { rep.push({ q, ...r }); seen.add(q.id); continue; }
    const os = (q.options || []).map((o) => ({ o, s: optSlide(q, o.id) })).filter((x) => x.s && hit(x.s.fid, x.s.page));
    if (os.length) opt.push({ q, why: os.some((x) => x.s.manual) ? "📌" : "", page: os[0].s.page, opts: os.map((x) => x.o.id) });
  }
  const ord = (a, b) => (b.why === "📌") - (a.why === "📌") || a.page - b.page || String(a.q.label).localeCompare(String(b.q.label), "ja");
  return { rep: rep.sort(ord), opt: opt.sort(ord) };
}
function renderSlideQs(fid, page, whole, lastQ) { // lastQ: 直前にこの一覧から開いた問題（色を付けて、その位置まで移動して表示）
  const f = fileInfo(fid); if (!f) return;
  const { rep, opt } = slideQs(fid, whole ? null : page);
  S.view = "slideqs"; setTitle("関連付けられた問題");
  S.sqState = { fid, page, whole, lastQ };
  const row = (x) => `<button class="list-item${x.q.id === lastQ ? " sq-last" : ""}" data-sq="${esc(x.q.id)}">${x.q.id === lastQ ? `<span class="sq-lasttag">↩ 直前に解いた問題</span>` : ""}<span class="small muted">${esc(x.q.subject)}・${esc(x.q.label || "")}${whole ? `・${esc(pl(fid, x.page))}` : ""}${x.why ? " 📌" : ""}${x.opts ? `・選択肢 ${esc(x.opts.join(","))}` : ""}</span><br>${esc(String(x.q.stem || "").replace(/\s+/g, " ").slice(0, 90))}</button>`;
  app().innerHTML = `<div class="card"><b>${esc(f.name)}</b> <span class="muted small">${whole ? "（資料全体）" : esc(pl(fid, page))}</span>
    <div class="row" style="margin-top:6px;gap:6px"><button class="chip small ${whole ? "" : "on"}" id="sq-page">このページ</button><button class="chip small ${whole ? "on" : ""}" id="sq-all">この資料全体</button></div></div>
    <div class="card"><b>代表スライドとして関連付けられた問題（${rep.length}）</b>${rep.length ? `<div class="list">${rep.map(row).join("")}</div>` : `<p class="small muted">ありません</p>`}</div>
    <div class="card"><b>選択肢の参考としてだけ関連付けられた問題（${opt.length}）</b>${opt.length ? `<div class="list">${opt.map(row).join("")}</div>` : `<p class="small muted">ありません</p>`}</div>`;
  $("#sq-page").onclick = () => renderSlideQs(fid, page, false, lastQ);
  $("#sq-all").onclick = () => renderSlideQs(fid, page, true, lastQ);
  app().querySelectorAll("[data-sq]").forEach((b) => (b.onclick = () => {
    const id = b.dataset.sq;
    if (SV.open && SV.fid) SV.home = { fid: SV.fid, page: SV.page }; // 問題を解く前に見ていたページ（↩ で戻る）
    openQuestion(id, () => renderSlideQs(fid, page, whole, id));
  }));
  const last = lastQ && app().querySelector(".sq-last");
  if (last) requestAnimationFrame(() => last.scrollIntoView({ block: "center" }));
  else window.scrollTo(0, 0);
}
function openQuestion(qid, back) { // 一覧から元の問題へ（1問だけの出題。回答すると保存済みのAI回答・メモが出る）
  const q = S.byId[qid]; if (!q) return toast("その問題は見つかりません（削除・非表示の可能性）");
  startQuiz([q], q.subject, { single: true, back });
}
function drawQaFor(box, q) { // 回答後の問題ページ：この問題の保存済みAI回答（自分＋みんなの共有分）
  if (!box) return;
  const xs = S.qa.filter((x) => x.qid === q.id && (x.mine || x.shared) && (!x.archived || S.qaArchQ));
  const nArch = S.qa.filter((x) => x.qid === q.id && x.mine && x.archived).length;
  box.innerHTML = xs.length || nArch ? `<div class="card"><div class="row"><b class="grow">この問題のAIの回答（${xs.length}）</b>
    ${nArch ? `<label class="small muted"><input type="checkbox" id="qaarq" ${S.qaArchQ ? "checked" : ""}> アーカイブも（${nArch}）</label>` : ""}</div>${xs.map((x) => qaCardHtml(x, "q")).join("")}</div>` : "";
  const redraw = () => drawQaFor(box, q);
  $("#qaarq", box) && ($("#qaarq", box).onchange = (e) => { S.qaArchQ = e.target.checked; redraw(); });
  bindQaCards(box, redraw);
}

// ---------------------------------------------------------------- 資料群（スライド参照・家のサーバーの資料など）
// 一覧と科目の割当は Worker から取る。割当はサイトで変えるとすぐ反映（publish 不要）
const UNASSIGNED = "（未割当）";
async function pullRes() { const d = await call("GET", "/api/resfiles"); S.res = { cat: d.cat, assign: d.assign || {}, owner: d.owner || "" }; applyRes(); }
async function pullResPins() { S.rpins = {}; for (const x of (await call("GET", "/api/respins")).pins || []) S.rpins[x.qid + "|" + x.g] = x; }
const resGroups = () => S.res?.cat?.groups || [{ key: "slides", name: "スライド参照" }];
const groupName = (g) => resGroups().find((x) => x.key === g)?.name || g;
function resEff(g, path, auto) { // サイトの手動割当（ファイル > 深いフォルダ > 浅いフォルダ）> 自動
  const a = S.res?.assign || {};
  if (a[`${g}:${path}`] !== undefined) return a[`${g}:${path}`];
  const parts = path.split("/").slice(0, -1);
  for (let i = parts.length; i > 0; i--) { const k = `${g}:${parts.slice(0, i).join("/")}/`; if (a[k] !== undefined) return a[k]; }
  return auto || "";
}
function applyRes() {
  const cat = S.res?.cat; if (!cat) return;
  S.resBy = {}; S.fileById = {};
  for (const f of cat.files) {
    let sj = resEff(f.g, f.path, f.auto);
    if (sj === "-") continue;                       // 「使わない」
    if (!sj || !S.subjects[sj]) sj = UNASSIGNED;
    const x = { ...f, subject: sj, lec: sj === f.auto ? f.lec : "", name: S.fnames?.[f.id] || f.name, orig: f.name };
    if (!S.fileById[f.id] || (f.g === "slides" && S.fileById[f.id].g !== "slides")) S.fileById[f.id] = x;
    ((S.resBy[f.g] ||= {})[sj] ||= []).push(x);
  }
  for (const n of Object.keys(S.subjects)) S.subjects[n].slides = S.resBy.slides?.[n] || [];
}
// ---------------------------------------------------------------- 資料の表示名の変更（ファイル ID で区別するので、名前を変えても取り違えない）
async function pullFnames() { S.fnames = {}; for (const x of (await call("GET", "/api/fnames")).names || []) S.fnames[x.fid] = x.name; }
function openRename(fid) {
  const f = fileInfo(fid); if (!f) return;
  const orig = f.orig || f.name;
  const d = dialog(`<h3>資料の表示名を変える</h3>
    <p class="small muted">サイトでの表示名だけを変えます。ファイルそのもの・ドライブ上の名前・関連付けは変わりません（ファイル ID で区別しています）。</p>
    <p class="small">元の名前: <b>${esc(orig)}</b><br>場所: ${esc(f.path || "")}<br>ファイル ID: <code>${esc(fid)}</code></p>
    <label class="field">表示名（空にすると元の名前に戻ります）</label><input id="fn" value="${esc(S.fnames?.[fid] || "")}" placeholder="${esc(orig)}">
    <div class="row" style="margin-top:10px"><button class="primary" id="save">保存（全員に反映）</button><span class="grow"></span><button id="close">閉じる</button></div><p class="small" id="st"></p>`);
  $("#close", d).onclick = () => d.close();
  $("#save", d).onclick = async () => {
    const name = $("#fn", d).value.trim();
    try {
      await call("POST", "/api/fname", { fid, name, orig: f.path || orig });
      if (name) (S.fnames ||= {})[fid] = name; else delete S.fnames[fid];
      applyRes(); d.close(); toast(name ? "表示名を変えました" : "元の名前に戻しました");
      if (SV.open) openSlides(SV.subject, SV.q, true, SV.fid, SV.page);
    } catch (e) { $("#st", d).textContent = "保存できません: " + e.message; }
  };
}
function resCands(q, g) { // 資料群（スライド参照以外）の、この問題の関連ページ：📌（全員で共有）＞ publish 時の自動
  if (!q) return [];
  const out = [], add = (fid, page, why) => { if (fileInfo(fid) && !out.some((c) => c.fid === fid && c.page === page)) out.push({ fid, page, why }); };
  const pin = S.rpins?.[q.id + "|" + g]; if (pin) add(pin.file, pin.page, "📌");
  for (const [fid, p] of q.rs?.[g] || []) add(fid, p, "");
  return out;
}
const groupHasFiles = (g) => Object.values(S.resBy?.[g] || {}).some((l) => l.length);
function resButtons(q) { // 問題の画面の「教科書」などのボタン（その科目に資料があるか、関連ページがあるとき）
  if (!S.online) return "";
  // その科目に割り当てた資料がなくても、資料群に資料があればボタンは出す（押すと、割り当てられている科目の資料を開く）
  return resGroups().filter((g) => g.key !== "slides" && (slideFiles(q.subject, g.key).length || resCands(q, g.key).length || groupHasFiles(g.key)))
    .map((g) => `<button data-rg="${esc(g.key)}" title="資料群「${esc(g.name)}」から、この問題に関係するところを開く">📚 ${esc(g.name)}</button>`).join("");
}
function bindResButtons(q) {
  app().querySelectorAll("[data-rg]").forEach((b) => (b.onclick = () => { SV.g = b.dataset.rg; openSlides(q.subject, q); }));
}

// ---------------------------------------------------------------- slides viewer（画面下部）
const PDFJS = "https://cdn.jsdelivr.net/npm/pdfjs-dist@4.10.38/build/";
const SV = { g: "slides", layout: lsx.getItem("mq.sp.layout") || (matchMedia("(min-width: 900px)").matches ? "side" : "bottom"), open: false, subject: "", q: null, files: [], fid: "", page: 1, cands: [], docs: new Map(), fit: matchMedia("(max-width: 600px)").matches ? "width" : "page", busy: 0, target: null, optQ: null, optEdit: false, query: "", texts: new Map(), tables: new Map(), tsheet: 0, tsel: null, tdrag: false, hidden: lsx.getItem("mq.sp.hid") !== "0" };
const unitKey = (u) => { const m = String(u || "").match(/\d+/); return m ? +m[0] : 999; };
function slideFiles(subject, g = "slides") {
  if (g === "slides" && !S.resBy) return S.subjects[subject]?.slides || [];
  return S.resBy?.[g]?.[subject] || [];
}
function slideCands(subject, q) { // この問題の関連ページ（代表の📌は他の科目のスライドでもよい）
  if (!q) return [];
  subject = q.subject;
  const files = slideFiles(subject), out = [];
  const add = (fid, page, why) => { if (fileInfo(fid) && !out.some((c) => c.fid === fid && c.page === page)) out.push({ fid, page, why }); };
  const pin = S.pins[q.id]; if (pin) add(pin.file, pin.page, "📌");
  for (const [fi, p] of q.sl || []) { // 新しい形はファイル ID、古い形は科目のスライド一覧の番号
    if (typeof fi === "string") add(fi, p, ""); else { const f = S.subjects[subject]?.slides?.[fi]; if (f) add(f.id, p, ""); }
  }
  if (!out.length) { const f = files.find((x) => x.lec && x.lec === q.unit); if (f) add(f.id, 1, ""); }
  return out;
}
function hasSlides(q) { return S.online && slideCands(q.subject, q).length > 0; }
function hasGroup(q, g) { return g && g !== "slides" ? S.online && (resCands(q, g).length > 0 || slideFiles(q.subject, g).length > 0) : hasSlides(q); }
let pdfjs = null;
async function loadPdfjs() {
  if (!pdfjs) { pdfjs = await import(PDFJS + "pdf.min.mjs"); pdfjs.GlobalWorkerOptions.workerSrc = PDFJS + "pdf.worker.min.mjs"; }
  return pdfjs;
}
// 資料の置き方（publish が決める）: kv・r2 = 全体／pages = 必要なページだけ（ほかは白紙）／link = 置かない（元ファイルで開く）
function inApp(f, pg) {
  if (!f || f.st === "link" || f.st === "wait") return false;
  return f.st !== "pages" || (f.x || []).some(([a, b]) => pg >= a && pg <= b);
}
function missHtml(f, pg) {
  if (f.st === "wait") return `<div class="sp-miss"><p>この資料は科目が決まっていないので、アプリに取り込んでいません</p><p class="small muted">設定 → 資料の割当 で科目を決めると、次の publish で取り込みます</p></div>`;
  return `<div class="sp-miss"><p>p.${pg} はアプリに取り込んでいません</p>` + (f.src
    ? `<a class="btn" href="${esc(f.src)}#page=${pg}" target="_blank" rel="noopener">元ファイルで開く（p.${pg}）↗</a><p class="small muted">開けるのは、その資料の置き場所にアクセスできる人だけです</p>`
    : "") + (S.online && f.st === "pages" ? `<p class="small muted">📌 でこのページを関連付けると、次の publish でアプリに取り込みます</p>` : "") + `</div>`;
}
// ---- 表（Excel・CSV）の表示。セル番号 = 10億 + シート×1000万 + 行×1000 + 列（行・列は1始まり）で「ページ」の代わりに使う
const CELL0 = 1e9;
const isCell = (n) => n >= CELL0;
const cellCode = (s, r, c) => CELL0 + s * 1e7 + (r + 1) * 1e3 + (c + 1);
const cellOf = (n) => { n -= CELL0; return { s: Math.floor(n / 1e7), r: Math.floor((n % 1e7) / 1e3) - 1, c: (n % 1e3) - 1 }; };
const colName = (c) => { let s = ""; c++; while (c > 0) { const m = (c - 1) % 26; s = String.fromCharCode(65 + m) + s; c = Math.floor((c - 1) / 26); } return s; };
function pl(fid, page) { // 「p.3」や「シート!B12」
  if (!isCell(page)) return "p." + page;
  const { s, r, c } = cellOf(page), t = SV.tables.get(fid + ":ok");
  return `${t?.sheets?.[s]?.name ? t.sheets[s].name + "!" : ""}${colName(c)}${r + 1}`;
}
const isTable = (f) => !!(f && f.tb && ["kv", "r2", "pages"].includes(f.st || "kv"));
async function getTable(fid) {
  let t = SV.tables.get(fid);
  if (!t) {
    const f = fileInfo(fid);
    t = (async () => {
      const r = await call("GET", "/api/slide/" + f.tb, null, true);
      let buf = await r.arrayBuffer();
      const head = new Uint8Array(buf.slice(0, 2));
      if (head[0] === 0x1f && head[1] === 0x8b) buf = await new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream("gzip"))).arrayBuffer();
      const j = JSON.parse(new TextDecoder().decode(buf));
      SV.tables.set(fid + ":ok", j);
      return j;
    })();
    SV.tables.set(fid, t);
    t.catch(() => SV.tables.delete(fid));
  }
  return t;
}
const bigrams = (t) => { const s = String(t || "").toLowerCase().replace(/\s+/g, ""), o = new Set(); for (let i = 0; i < s.length - 1; i++) o.add(s.slice(i, i + 2)); return o; };
function relatedRows(sheet, q) { // 問題の文と近い行（上位3つ）
  if (!q) return [];
  const ans = (q.options || []).filter((o) => (q.answer || []).includes(o.id)).map((o) => o.text + " " + (o.expl || "")).join(" ");
  const qb = bigrams((q.stem || "") + " " + ans + " " + (q.expl || "").slice(0, 400));
  if (!qb.size) return [];
  const sc = sheet.rows.map((row, i) => { const b = bigrams(row.join(" ")); let n = 0; b.forEach((x) => qb.has(x) && n++); return [n / Math.sqrt(b.size + 4), i]; })
    .filter((x) => x[0] > 0.6).sort((a, b) => b[0] - a[0]);
  return sc.slice(0, 3).map((x) => x[1]);
}
async function drawTable(f, ticket) {
  const box = $("#sp-pages"), msg = $("#sp-msg"), view = $("#sp-view");
  if (!SV.tables.has(f.id + ":ok")) { msg.textContent = "表を読み込み中…"; box.textContent = ""; }
  const t = await getTable(f.id);
  if (ticket !== SV.busy) return;
  msg.textContent = "";
  if (!t.sheets.length) { msg.textContent = "表が空です"; return; }
  const want = isCell(SV.page) ? cellOf(SV.page) : null;
  if (want && want.s < t.sheets.length) SV.tsheet = want.s;
  if (SV.tfid !== f.id) { SV.tfid = f.id; if (!want) SV.tsheet = 0; SV.tsel = null; }
  SV.tsheet = Math.min(SV.tsheet || 0, t.sheets.length - 1);
  const si = SV.tsheet, sh = t.sheets[si], q = SV.target?.q || SV.q || SV.optQ;
  const rel = new Set(want ? [] : relatedRows(sh, q));
  const pins = new Set(Object.values(S.pins || {}).concat(Object.values(S.rpins || {}), Object.values(S.optpins || {}))
    .filter((p) => p.file === f.id && isCell(+p.page)).map((p) => +p.page));
  const cover = new Set(), span = {};
  for (const [r1, c1, r2, c2] of sh.merges || []) { span[r1 + ":" + c1] = [r2 - r1 + 1, c2 - c1 + 1]; for (let r = r1; r <= r2; r++) for (let c = c1; c <= c2; c++) if (r !== r1 || c !== c1) cover.add(r + ":" + c); }
  const nc = Math.max(0, ...sh.rows.map((r) => r.length)), LIM = 3000;
  const rows = sh.rows.slice(0, SV.tall ? sh.rows.length : LIM);
  const head = `<tr><th class="tb-corner"></th>${Array.from({ length: nc }, (_, c) => `<th style="${sh.w?.[c] ? `min-width:${Math.min(40, sh.w[c]) * 0.55}em` : ""}">${colName(c)}</th>`).join("")}</tr>`;
  const body = rows.map((row, r) => `<tr class="${rel.has(r) ? "rel" : ""}"><th>${r + 1}</th>${Array.from({ length: nc }, (_, c) => {
    if (cover.has(r + ":" + c)) return "";
    const sp = span[r + ":" + c], code = cellCode(si, r, c);
    return `<td data-r="${r}" data-c="${c}"${sp ? ` rowspan="${sp[0]}" colspan="${sp[1]}"` : ""} class="${pins.has(code) ? "pin" : ""}">${esc(row[c] || "")}</td>`;
  }).join("")}</tr>`).join("");
  box.innerHTML = `<div class="tb-tabs">${t.sheets.map((x, i) => `<button class="chip small ${i === si ? "on" : ""}" data-sh="${i}">${esc(x.name)}</button>`).join("")}
      ${rel.size ? `<span class="small muted">　色の付いた行が、この問題に近い行です</span>` : ""}</div>
    <div class="tb-wrap"><table class="tb" tabindex="-1"><thead>${head}</thead><tbody>${body}</tbody></table>
    ${sh.rows.length > rows.length ? `<p class="center"><button class="ghost small" id="tb-all">残りの ${sh.rows.length - rows.length} 行も表示</button></p>` : ""}
    ${sh.cut ? `<p class="small muted center">この表は大きいので、先頭の ${sh.rows.length} 行だけ取り込んでいます</p>` : ""}</div>`;
  SV.els = [];
  box.querySelectorAll("[data-sh]").forEach((b) => (b.onclick = () => { SV.tsheet = +b.dataset.sh; SV.tsel = null; SV.page = 1; drawPage(); }));
  const all = $("#tb-all", box); if (all) all.onclick = () => { SV.tall = true; drawPage(); };
  const tb = $("table.tb", box);
  tb.addEventListener("pointerdown", (e) => { const td = e.target.closest("td"); if (!td || e.button) return; view.focus({ preventScroll: true });
    if (e.pointerType === "mouse") e.preventDefault();
    const r = +td.dataset.r, c = +td.dataset.c; SV.tsel = e.shiftKey && SV.tsel ? { ...SV.tsel, r2: r, c2: c } : { r1: r, c1: c, r2: r, c2: c }; SV.tdrag = e.pointerType === "mouse"; paintSel(); });
  tb.addEventListener("pointerover", (e) => { if (!SV.tdrag) return; const td = e.target.closest("td"); if (!td) return; SV.tsel.r2 = +td.dataset.r; SV.tsel.c2 = +td.dataset.c; paintSel(); });
  if (want) { SV.tsel = { r1: want.r, c1: want.c, r2: want.r, c2: want.c }; paintSel(true); }
  else if (rel.size) { const r0 = [...rel][0]; const tr = tb.tBodies[0].rows[r0]; if (tr) view.scrollTop = tr.offsetTop - 40; paintSel(); }
  else paintSel();
}
function paintSel(scroll) { // 選んだセル（範囲）を表示し、SV.page を「選んだ左上のセル」にする
  const tb = $("#sp-pages table.tb"); if (!tb) return;
  tb.querySelectorAll("td.sel,td.act").forEach((x) => x.classList.remove("sel", "act"));
  const s = SV.tsel;
  if (!s) { syncPageUi(); return; }
  const [ra, rb] = [Math.min(s.r1, s.r2), Math.max(s.r1, s.r2)], [ca, cb] = [Math.min(s.c1, s.c2), Math.max(s.c1, s.c2)];
  tb.querySelectorAll("td[data-r]").forEach((td) => { const r = +td.dataset.r, c = +td.dataset.c; if (r >= ra && r <= rb && c >= ca && c <= cb) td.classList.add("sel"); });
  const act = tb.querySelector(`td[data-r="${s.r2}"][data-c="${s.c2}"]`); if (act) act.classList.add("act");
  SV.page = cellCode(SV.tsheet, ra, ca);
  if (scroll && act) act.scrollIntoView({ block: "center", inline: "nearest" });
  syncPageUi();
}
function tableKey(e) { // 矢印で移動（Shift で範囲）・Ctrl/⌘+C でコピー
  const s = SV.tsel, t = SV.tables.get(SV.fid + ":ok"); if (!s || !t) return false;
  const sh = t.sheets[SV.tsheet], mv = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] }[e.key];
  if (mv) {
    const nr = Math.max(0, Math.min(sh.rows.length - 1, s.r2 + mv[0])), nc = Math.max(0, s.c2 + mv[1]);
    SV.tsel = e.shiftKey ? { ...s, r2: nr, c2: nc } : { r1: nr, c1: nc, r2: nr, c2: nc };
    paintSel(true); return true;
  }
  return false;
}
function tableCopy(e) {
  const s = SV.tsel, t = SV.tables.get(SV.fid + ":ok"); if (!SV.open || !s || !t || !$("#sp-pages table.tb")) return;
  if (/INPUT|TEXTAREA/.test(document.activeElement?.tagName || "") || String(window.getSelection())) return;
  const sh = t.sheets[SV.tsheet];
  const [ra, rb] = [Math.min(s.r1, s.r2), Math.max(s.r1, s.r2)], [ca, cb] = [Math.min(s.c1, s.c2), Math.max(s.c1, s.c2)];
  const tsv = [];
  for (let r = ra; r <= rb; r++) { const row = []; for (let c = ca; c <= cb; c++) row.push(String(sh.rows[r]?.[c] ?? "").replace(/[\t\n]/g, " ")); tsv.push(row.join("\t")); }
  e.clipboardData.setData("text/plain", tsv.join("\n")); e.preventDefault();
  toast(`${(rb - ra + 1) * (cb - ca + 1)} セルをコピーしました`);
}
document.addEventListener("copy", tableCopy);
window.addEventListener("pointerup", () => (SV.tdrag = false));

async function getDoc(fid) {
  let d = SV.docs.get(fid);
  if (!d) {
    const f = fileInfo(fid);
    if (f?.st === "link" || f?.st === "wait") return Promise.reject(new Error("この資料はアプリに置いていません（元ファイルで開いてください）"));
    d = (async () => {
      const r = await call("GET", "/api/slide/" + (f?.v || fid), null, true);
      const bytes = new Uint8Array(await r.arrayBuffer());
      const lib = await loadPdfjs();
      const doc = await lib.getDocument({ data: bytes.slice(), cMapUrl: PDFJS.replace("/build/", "/cmaps/"), cMapPacked: true,
        standardFontDataUrl: PDFJS.replace("/build/", "/standard_fonts/") }).promise;
      return { bytes, doc };
    })();
    SV.docs.set(fid, d);
    d.catch(() => SV.docs.delete(fid));
  }
  return d;
}
function panel() {
  let el = $("#slidepanel");
  if (el) return el;
  el = document.createElement("div");
  el.id = "slidepanel"; el.hidden = true;
  el.innerHTML = `<div class="sp-grip" title="ドラッグで大きさを変更"></div>
    <div class="sp-bar">
      <button class="ghost icon" id="sp-home" hidden title="問題を解いていたページへ戻る：関連付けられた問題の一覧から問題を開いたときに見ていたスライドのページに戻ります（参考スライドや調べものでほかのページへ移ったあとでも）">↩</button>
      <button class="ghost icon" id="sp-qs" title="このページの問題：このページ（またはこの資料）に関連付けられた問題を一覧で表示">📋</button>
      <select id="sp-grp" hidden title="資料群"></select><select id="sp-subj" hidden title="科目"></select><select id="sp-file" title="資料"></select>
      <button class="ghost icon" id="sp-ren" title="表示名を変更：この資料のサイトでの表示名を変える（ファイル ID で区別するので取り違えません）">✏</button>
      <span class="sp-nav"><button class="ghost" id="sp-prev" title="前のページ（←）">‹</button>
      <input id="sp-page" inputmode="numeric" title="ページ番号（入力して移動）"><span class="muted" id="sp-total"></span>
      <button class="ghost" id="sp-next" title="次のページ（→）">›</button></span>
      <span id="sp-cands" class="sp-cands"></span>
      <button class="ghost icon" id="sp-memo" title="このページをメモに追加：このページへの参照つきのメモを、この問題に投稿（タイトルはページの文字から。あとで編集できます）">📝</button>
      <span class="grow"></span>
      <button class="ghost icon" id="sp-hid" title="見えない文字：背景と同じ色で隠れている文字を灰色で表示する／しない"></button>
      <button class="ghost icon" id="sp-layout" title="表示位置の切り替え"></button>
      <button class="ghost icon" id="sp-fit" title="ページ全体／幅に合わせる"></button>
      <button class="ghost icon" id="sp-tab" title="別タブで開く">↗</button>
      <button class="ghost icon" id="sp-close" title="閉じる">✕</button>
    </div>
    <div class="sp-row2">
      <button class="ghost icon" id="sp-find" title="検索：このスライド内（☑全科目 で全科目）を文字で検索">🔍</button>
      <button class="ghost icon" id="sp-note" title="スライドにメモ：押すとメモモード。ページ上をドラッグ（またはクリック）して範囲を選ぶと、そこにメモを付けられます。メモを付けると自動で終わります（メモの画面で「続けて付ける」にすると続きます）">🗒</button>
      <span class="sp-sbar" id="sp-sbar" hidden><input id="sp-q" placeholder="検索（Enterで次へ）" title="検索語（スペースで区切ると全部を含むページ）"><button class="ghost" id="sp-qp" title="前の一致へ">↑</button><button class="ghost" id="sp-qn" title="次の一致へ">↓</button>
        <label class="small muted" title="全科目の資料から探す"><input type="checkbox" id="sp-qall"> 全科目</label><span class="small muted" id="sp-qc"></span><button class="ghost" id="sp-qx" title="検索を閉じる">✕</button></span>
      <span id="sp-rep"></span>
      <button class="ghost icon" id="sp-pin" title="このページを関連付け：いま表示しているページを、この問題の代表の参考ページとして登録（全員に反映）">📌</button>
      <span class="sp-opts" id="sp-opts" hidden></span>
    </div>
    <div class="sp-qhits" id="sp-qhits" hidden></div>
    <div class="sp-view" id="sp-view" tabindex="0"><div id="sp-pages"></div><p class="muted center" id="sp-msg"></p></div>`;
  document.body.appendChild(el);
  $("#sp-close").onclick = closeSlides;
  $("#sp-layout").onclick = () => { SV.layout = SV.layout === "side" ? "bottom" : "side"; lsx.setItem("mq.sp.layout", SV.layout); applyLayout(); drawPage(); };
  $("#sp-prev").onclick = () => goPage(SV.page - 1);
  $("#sp-next").onclick = () => goPage(SV.page + 1);
  $("#sp-page").onchange = (e) => goPage(parseInt(e.target.value, 10) || 1);
  $("#sp-file").onchange = (e) => showSlide(e.target.value, 1);
  $("#sp-fit").onclick = () => { SV.fit = SV.fit === "page" ? "width" : "page"; drawPage(); };
  $("#sp-tab").onclick = openSlideTab;
  $("#sp-pin").onclick = pinSlide;
  $("#sp-memo").onclick = memoFromPage;
  $("#sp-qs").onclick = () => renderSlideQs(SV.fid, SV.page, true);
  $("#sp-home").onclick = slideHome;
  $("#sp-ren").onclick = () => (S.online ? openRename(SV.fid) : toast("オンラインのときだけ変えられます"));
  $("#sp-subj").onchange = (e) => { const sj = e.target.value; openSlides(sj, SV.q || SV.optQ, false, slideFiles(sj, SV.g)[0]?.id, 1); };
  $("#sp-grp").onchange = (e) => {
    SV.g = e.target.value; const q = SV.q || SV.optQ;
    const sj = slideFiles(SV.subject, SV.g).length ? SV.subject : Object.keys(S.resBy?.[SV.g] || {})[0];
    if (sj) openSlides(sj, q && q.subject === sj ? q : null);
  };
  const findToggle = (on) => { const b = $("#sp-sbar"); b.hidden = !on; $("#sp-find").hidden = on; $("#sp-qhits").hidden = true; drawOptBar(); if (on) $("#sp-q").focus(); else { SV.query = ""; markHits(); } };
  $("#sp-find").onclick = () => findToggle($("#sp-sbar").hidden);
  $("#sp-note").onclick = () => setNoteMode(!SV.noteMode);
  bindNoteDraw($("#sp-pages", el));
  $("#sp-qx").onclick = () => findToggle(false);
  $("#sp-q").onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); $("#sp-qall").checked ? searchAllUi() : searchSlides(e.shiftKey ? -1 : 1, true); } };
  $("#sp-qn").onclick = () => searchSlides(1, false); $("#sp-qp").onclick = () => searchSlides(-1, false);
  const hidUi = () => { const b = $("#sp-hid"); b.textContent = SV.hidden ? "◐" : "○"; b.classList.toggle("on", SV.hidden); b.title = `見えない文字：背景と同じ色で隠れている文字を灰色で表示${SV.hidden ? "中（押すと表示しない）" : "しない（押すと表示）"}`; };
  hidUi();
  $("#sp-hid").onclick = () => { SV.hidden = !SV.hidden; lsx.setItem("mq.sp.hid", SV.hidden ? "1" : "0"); hidUi(); drawPage(); };
  // 大きさの変更（ドラッグ）: 下表示なら高さ、右表示なら幅
  const grip = $(".sp-grip", el);
  grip.onpointerdown = (e) => {
    e.preventDefault(); grip.setPointerCapture(e.pointerId);
    const x0 = e.clientX, y0 = e.clientY, h0 = el.offsetHeight, w0 = el.offsetWidth;
    grip.onpointermove = (m) => {
      if (SV.layout === "side") el.style.setProperty("--spw", Math.max(280, Math.min(window.innerWidth - 260, w0 + x0 - m.clientX)) + "px");
      else el.style.height = Math.max(160, Math.min(window.innerHeight - 80, h0 + y0 - m.clientY)) + "px";
      padBody();
    };
    grip.onpointerup = () => {
      grip.onpointermove = null;
      lsx.setItem(SV.layout === "side" ? "mq.sp.w" : "mq.sp.h", SV.layout === "side" ? el.offsetWidth : el.offsetHeight);
      drawPage();
    };
  };
  // 連続スクロール: ふつうのPDFと同じく、スクロール・スワイプ・ホイール・上下キーでそのまま送れる
  const view = $("#sp-view", el);
  view.addEventListener("pointerdown", () => view.focus({ preventScroll: true }));
  let raf = 0; view.addEventListener("scroll", () => { if (!raf) raf = requestAnimationFrame(() => { raf = 0; trackPage(); }); }, { passive: true });
  document.addEventListener("keydown", (e) => {
    if (!SV.open) return;
    const tag = document.activeElement?.tagName || "";
    if (/INPUT|TEXTAREA|SELECT/.test(tag)) return;
    if ($("#sp-pages table.tb")) { if (tableKey(e)) e.preventDefault(); return; }
    if (e.key === "ArrowRight") { e.preventDefault(); goPage(SV.page + 1); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); goPage(SV.page - 1); }
    // 上下キー・PageUp/Down・Space は、スライド側にフォーカスがあれば通常のスクロールに任せる
  });
  let rt; window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => { if (SV.open) { applyLayout(); drawPage(); } }, 150); });
  return el;
}
function applyLayout() {
  const el = panel(), side = SV.layout === "side";
  el.classList.toggle("side", side);
  document.body.classList.toggle("sp-side", SV.open && side);
  if (side) { el.style.height = ""; el.style.setProperty("--spw", (Math.min(Number(lsx.getItem("mq.sp.w")) || Math.round(window.innerWidth * 0.46), window.innerWidth - 260)) + "px"); }
  else { el.style.removeProperty("--spw"); el.style.height = (Number(lsx.getItem("mq.sp.h")) || Math.round(window.innerHeight * (window.innerWidth <= 600 ? 0.5 : 0.45))) + "px"; }
  const lb = $("#sp-layout"); lb.textContent = side ? "▭" : "◫"; lb.title = side ? "下に表示：スライドを画面の下側に移す" : "右に並べる：スライドを画面の右側に移す";
  padBody();
}
function padBody() {
  const el = $("#slidepanel"), side = SV.layout === "side";
  document.body.style.paddingBottom = SV.open && !side ? el.offsetHeight + 16 + "px" : "";
  document.body.style.paddingRight = SV.open && side ? el.offsetWidth + "px" : "";
}
function openSlides(subject, q, keepPage = false, fid = null, page = 1) {
  const r = openSlides0(subject, q, keepPage, fid, page); syncTarget(); return r;
}
function openSlides0(subject, q, keepPage, fid, page) {
  const el = panel();
  if (SV.target && q && SV.target.q.id !== q.id) SV.target = null;
  if (q) SV.optQ = q;
  const sameQ = SV.open && SV.q && q && SV.q.id === q.id;
  SV.g = SV.g || "slides";
  SV.subject = subject; SV.q = q; SV.files = slideFiles(subject, SV.g); SV.cands = SV.g === "slides" ? slideCands(subject, q) : resCands(q, SV.g);
  if (!SV.files.length && SV.g !== "slides" && SV.cands.length) { // 関連ページは別の科目の資料にある
    const f = fileInfo(SV.cands[0].fid); if (f && f.subject !== subject) return openSlides0(f.subject, q, false, SV.cands[0].fid, SV.cands[0].page);
  }
  if (!SV.files.length && SV.g !== "slides" && groupHasFiles(SV.g)) { // この科目には割り当てていない → 資料群の中身を見せて、設定で割り当てられるようにする
    const by = S.resBy[SV.g], alt = Object.keys(by).find((n) => n !== subject && n !== UNASSIGNED && by[n].length) || (by[UNASSIGNED]?.length ? UNASSIGNED : "");
    if (alt && alt !== subject) { toast(`この科目に割り当てた「${groupName(SV.g)}」の資料はまだありません（設定 → 資料の割当 で科目を決められます）`); return openSlides0(alt, q, false, null, 1); }
  }
  if (!SV.files.length) { toast(SV.g === "slides" ? "この科目の講義スライドはありません" : `この科目の「${groupName(SV.g)}」の資料はありません`); return; }
  SV.open = true; el.hidden = false; applyLayout();
  $("#sp-file").innerHTML = SV.files.map((f) => `<option value="${f.id}">${esc((f.lec ? f.lec + " " : "") + f.name)}</option>`).join("");
  $("#sp-pin").hidden = !memoQ(); $("#sp-memo").hidden = !memoQ();
  const subs = [...Object.keys(S.subjects).filter((n) => slideFiles(n, SV.g).length), ...(S.resBy?.[SV.g]?.[UNASSIGNED] ? [UNASSIGNED] : [])];
  $("#sp-subj").hidden = subs.length < 2; $("#sp-subj").innerHTML = subs.map((n) => `<option ${n === subject ? "selected" : ""}>${esc(n)}</option>`).join("");
  const gs = resGroups().filter((g) => Object.keys(S.subjects).some((n) => slideFiles(n, g.key).length) || (S.resBy?.[g.key]?.[UNASSIGNED] || []).length);
  $("#sp-grp").hidden = gs.length < 2; $("#sp-grp").innerHTML = gs.map((g) => `<option value="${esc(g.key)}" ${g.key === SV.g ? "selected" : ""}>${esc(g.name)}</option>`).join("");
  $("#sp-cands").innerHTML = SV.cands.length ? `<span class="small muted">関連:</span>` + SV.cands.map((c, i) => {
    const f = fileInfo(c.fid);
    return `<button class="chip small" data-cand="${i}" title="${esc(f.subject + " / " + f.name)}">${c.why}${esc(f.subject !== subject ? f.subject + " " : "")}${esc(f.lec || "")} ${isTable(f) && !isCell(c.page) ? "関連行" : pl(c.fid, c.page)}</button>`;
  }).join("") : "";
  $("#sp-cands").querySelectorAll("[data-cand]").forEach((b) => (b.onclick = () => { const c = SV.cands[+b.dataset.cand]; goSlide(c.fid, c.page); }));
  if (SV.fid && SV.files.some((f) => f.id === SV.fid)) $("#sp-file").value = SV.fid;
  drawOptBar();
  if (fid) return showSlide(fid, page);
  if (keepPage && sameQ) return drawPage();
  const c = SV.cands[0];
  if (c && !SV.files.some((f) => f.id === c.fid)) return openSlides0(subjOfFile(c.fid), q, false, c.fid, c.page);
  return c ? showSlide(c.fid, c.page) : showSlide(SV.fid && SV.files.some((f) => f.id === SV.fid) ? SV.fid : SV.files[0].id, keepPage ? SV.page : 1);
}
function goSlide(fid, page) { // 表示中の科目になければ、そのファイルの科目に切り替えて開く（問題はそのまま）
  if (SV.files.some((f) => f.id === fid)) return showSlide(fid, page);
  const f = fileInfo(fid); if (!f) return;
  if (f.g && f.g !== SV.g) SV.g = f.g;
  openSlides(f.subject, SV.q || SV.optQ, false, fid, page);
}
function syncTarget() { // 選択肢ごとの参考スライドを選んでいる間の表示
  const t = SV.target, pin = $("#sp-pin"); if (!pin) return;
  $("#sp-cands").querySelectorAll(".tag.warn").forEach((x) => x.remove());
  if (t) { pin.hidden = false; pin.textContent = `📌 選択肢 ${t.opt} の参考にする`; pin.title = `このページを、選択肢 ${t.opt} の参考ページとして登録（全員に反映）`; $("#sp-cands").insertAdjacentHTML("afterbegin", `<span class="tag warn">選択肢 ${esc(t.opt)} の参考ページを選択中</span>`); }
  else { pin.textContent = "📌"; pin.title = "このページを関連付け：いま表示しているページを、この問題の代表の参考ページとして登録（全員に反映）"; }
}
function slidesNeutral(subject) { // 未回答の問題に移ったとき：前の問題の候補を消す（答えのネタばれ防止）
  if (!SV.open) return;
  if (!slideFiles(subject, SV.g).length) { if (SV.g === "slides") return; SV.g = "slides"; if (!slideFiles(subject).length) return; }
  if (SV.subject !== subject) { openSlides(subject, null); return; }
  SV.q = null; SV.cands = []; SV.target = null; SV.optQ = S.session?.qs?.[S.session.i] || null; SV.optEdit = false; drawOptBar();
  $("#sp-cands").innerHTML = `<span class="small muted">回答すると関連ページが出ます</span>`; $("#sp-pin").hidden = !memoQ(); $("#sp-memo").hidden = !memoQ();
}
function closeSlides() { SV.open = false; SV.target = null; SV.optEdit = false; $("#slidepanel").hidden = true; document.body.classList.remove("sp-side"); padBody(); }
async function showSlide(fid, page) {
  const same = SV.fid === fid && SV.els?.length && SV.els[0].isConnected;
  SV.fid = fid; SV.page = page; $("#sp-file").value = fid;
  if (same) { { const fb = $("#sp-fit"); fb.textContent = SV.fit === "page" ? "↔" : "⤢"; fb.title = SV.fit === "page" ? "幅に合わせる：ページの横幅いっぱいに表示" : "全体を表示：ページ全体が見えるように表示"; } goPage(page); } else await drawPage();
}
function goPage(n) {
  const f = SV.files.find((x) => x.id === SV.fid); if (!f) return;
  if (isTable(f)) { // 表: セル番号ならそのセルへ、ページ番号（自動の関連）なら近い行を示す
    if (isCell(n)) { const c = cellOf(n); SV.page = n; if (c.s !== SV.tsheet) { SV.tsheet = c.s; drawPage(); return; } SV.tsel = { r1: c.r, c1: c.c, r2: c.r, c2: c.c }; paintSel(true); }
    else if (!$("#sp-pages table.tb")) drawPage();
    return;
  }
  SV.page = Math.max(1, Math.min(f.pages, n)); syncPageUi();
  if (f.st === "link" || f.st === "wait") { $("#sp-msg").innerHTML = missHtml(f, SV.page); return; }
  const el = SV.els?.[SV.page - 1]; if (el) $("#sp-view").scrollTop = el.offsetTop - 6;
}
function syncPageUi() {
  const f = SV.files.find((x) => x.id === SV.fid); if (!f) return;
  const inp = $("#sp-page"); if (document.activeElement !== inp) inp.value = SV.page;
  $("#sp-total").textContent = isTable(f) ? (isCell(SV.page) ? "選択: " + pl(f.id, SV.page) : "セルを選ぶと関連付けできます") : " / " + f.pages;
  $("#sp-cands").querySelectorAll("[data-cand]").forEach((b) => { const c = SV.cands[+b.dataset.cand]; b.classList.toggle("on", c.fid === SV.fid && c.page === SV.page); });
  const q = SV.q || SV.optQ;
  $("#sp-opts")?.querySelectorAll("[data-osb]").forEach((b) => { const sl = q && optSlide(q, b.dataset.osb); b.classList.toggle("on", !!sl && sl.fid === SV.fid && sl.page === SV.page); });
  homeUi();
  followSlideQs();
}
function homeUi() { const b = $("#sp-home"); if (b) b.hidden = !SV.home || (SV.home.fid === SV.fid && String(SV.home.page) === String(SV.page)); }
function slideHome() { // 問題を解いていたスライドのページへ戻る
  const h = SV.home; if (!h) return;
  if (!fileInfo(h.fid)) return toast("そのスライドは見つかりません");
  if (h.fid === SV.fid) goPage(h.page); else openSlideAt(h.fid, h.page, SV.q || SV.optQ);
}
function followSlideQs() { // 「関連付けられた問題」を「このページ」で表示中なら、スライドを進める・戻すたびに今のページの一覧に替える
  const st = S.sqState;
  if (S.view !== "slideqs" || !st || st.whole || (st.fid === SV.fid && String(st.page) === String(SV.page))) return;
  clearTimeout(followSlideQs.t);
  followSlideQs.t = setTimeout(() => {
    if (S.view === "slideqs" && !S.sqState?.whole && SV.fid && SV.page) renderSlideQs(SV.fid, SV.page, false, S.sqState?.lastQ);
  }, 250);
}
function trackPage() { // スクロール位置から「いま見ているページ」を求める
  if (!SV.els?.length || $("#sp-pages table.tb")) return;
  const view = $("#sp-view"), y = view.scrollTop + view.clientHeight * 0.35;
  let lo = 0, hi = SV.els.length - 1;
  while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (SV.els[mid].offsetTop <= y) lo = mid; else hi = mid - 1; }
  if (SV.page !== lo + 1) { SV.page = lo + 1; syncPageUi(); }
}
async function drawPage() { // ファイル切替・サイズ変更・表示方法変更のときに、全ページ分の枠を作り直す
  if (!SV.open) return;
  const f = SV.files.find((x) => x.id === SV.fid); if (!f) return;
  const ticket = ++SV.busy;
  if (SV.io) { SV.io.disconnect(); SV.io = null; }
  { const fb = $("#sp-fit"); fb.textContent = SV.fit === "page" ? "↔" : "⤢"; fb.title = SV.fit === "page" ? "幅に合わせる：ページの横幅いっぱいに表示" : "全体を表示：ページ全体が見えるように表示"; }
  syncPageUi();
  const msg = $("#sp-msg"), box = $("#sp-pages"), view = $("#sp-view");
  if (f.st === "link" || f.st === "wait") { box.replaceChildren(); SV.els = []; msg.innerHTML = missHtml(f, SV.page); return; }
  tableMode(isTable(f));
  loadNotes(f.id).then(() => (SV.els || []).forEach((d) => d._ok && drawNotes(d))).catch(() => {});
  if (isTable(f)) { try { await drawTable(f, ticket); } catch (e) { if (ticket === SV.busy) msg.textContent = "表示できません: " + e.message; } return; }
  try {
    if (!SV.docs.has(f.id)) { msg.textContent = "スライドを読み込み中…"; box.textContent = ""; SV.els = []; }
    const { doc } = await getDoc(f.id);
    if (ticket !== SV.busy) return;
    const sizes = await Promise.all(Array.from({ length: doc.numPages }, async (_, i) => { const v = (await doc.getPage(i + 1)).getViewport({ scale: 1 }); return [v.width, v.height]; }));
    if (ticket !== SV.busy) return;
    msg.textContent = "";
    const dpr = window.devicePixelRatio || 1;
    const els = sizes.map(([w, h], i) => {
      const wFit = (view.clientWidth - 24) / w, hFit = (view.clientHeight - 14) / h;
      const scale = SV.fit === "page" ? Math.min(wFit, hFit) : wFit;
      const d = document.createElement("div"); d.className = "sp-pg"; d.dataset.i = i + 1;
      d.style.width = Math.floor(w * scale) + "px"; d.style.height = Math.floor(h * scale) + "px";
      d._scale = scale; return d;
    });
    box.replaceChildren(...els); SV.els = els;
    SV.io = new IntersectionObserver((ents) => {
      for (const e of ents) e.isIntersecting ? renderPg(e.target, doc, dpr, ticket) : releasePg(e.target);
    }, { root: view, rootMargin: "150% 0px" });
    els.forEach((d) => SV.io.observe(d));
    view.scrollTop = els[SV.page - 1] ? els[SV.page - 1].offsetTop - 6 : 0;
    syncPageUi();
  } catch (e) { if (ticket === SV.busy) { $("#sp-pages").textContent = ""; msg.textContent = "表示できません: " + e.message; } }
}
function tableMode(on) { // 表のときは、ページ送り・検索・見えない文字・全体表示を隠す
  const el = $("#slidepanel"); if (!el) return;
  el.classList.toggle("tbmode", on);
  ["#sp-prev", "#sp-next", "#sp-page", "#sp-find", "#sp-hid", "#sp-fit"].forEach((k) => { const x = $(k); if (x) x.hidden = on; });
}
async function renderPg(d, doc, dpr, ticket) {
  if (d._ok || d._busy) return;
  const fi = fileInfo(SV.fid);
  if (fi?.st === "pages" && !inApp(fi, +d.dataset.i)) { d.innerHTML = missHtml(fi, +d.dataset.i); d.classList.add("miss"); d._ok = true; return; }
  d._busy = true;
  try {
    const lib = await loadPdfjs();
    const page = await doc.getPage(+d.dataset.i), vp = page.getViewport({ scale: d._scale * dpr }), vp1 = page.getViewport({ scale: d._scale });
    const cv = document.createElement("canvas"); cv.width = vp.width; cv.height = vp.height;
    cv.style.width = "100%"; cv.style.height = "100%";
    const ctx = cv.getContext("2d");
    await page.render({ canvasContext: ctx, viewport: vp }).promise;
    if (SV.hidden) await fixInvisible(page, ctx, vp, lib).catch(() => {});
    if (!(ticket === SV.busy && d.isConnected)) return;
    d.replaceChildren(cv); d._ok = true;
    // 文字レイヤ（ドラッグで文字選択・コピー、検索の強調表示）
    try {
      const tl = document.createElement("div"); tl.className = "textLayer"; tl.style.setProperty("--scale-factor", vp1.scale); d.append(tl);
      await new lib.TextLayer({ textContentSource: page.streamTextContent(), container: tl, viewport: vp1 }).render();
      tl._spans = [...tl.querySelectorAll("span")]; markHits(d);
    } catch (e) {}
    // PDF のコメント（付箋・ハイライトの注釈）
    try {
      const anns = (await page.getAnnotations()).filter((a) => (a.contentsObj?.str || a.contents || "").trim() && a.subtype !== "Popup" && a.rect);
      if (anns.length) {
        const al = document.createElement("div"); al.className = "annl"; d.append(al);
        for (const a of anns) {
          const [x1, y1, x2, y2] = vp1.convertToViewportRectangle(a.rect), m = document.createElement("div");
          const txt = (a.contentsObj?.str || a.contents).trim();
          m.className = "annm" + (a.subtype === "Text" ? " icon" : " box");
          m.style.left = Math.min(x1, x2) + "px"; m.style.top = Math.min(y1, y2) + "px";
          if (a.subtype !== "Text") { m.style.width = Math.abs(x2 - x1) + "px"; m.style.height = Math.abs(y2 - y1) + "px"; }
          m.innerHTML = `${a.subtype === "Text" ? "💬" : ""}<div class="annpop pre">${esc(txt)}</div>`;
          m.onclick = (e) => { e.stopPropagation(); al.querySelectorAll(".annm.open").forEach((x) => x !== m && x.classList.remove("open")); m.classList.toggle("open"); };
          al.append(m);
        }
      }
    } catch (e) {}
    drawNotes(d);
  } catch (e) {} finally { d._busy = false; }
}
// ---------------------------------------------------------------- スライドに直接付けるメモ（ページ上の範囲に付箋）
async function loadNotes(fid, force) {
  S.snotes ||= {};
  if (S.snotes[fid] && !force) return S.snotes[fid];
  if (!S.online) return (S.snotes[fid] = S.snotes[fid] || []);
  S.snotes[fid] = (await call("GET", "/api/slidenotes?fid=" + encodeURIComponent(fid))).notes || [];
  await replayPath("/api/slidenote");
  return S.snotes[fid];
}
function drawNotes(d) {
  d.querySelector(".snl")?.remove();
  const page = +d.dataset.i, ns = (S.snotes?.[SV.fid] || []).filter((n) => n.page === page);
  if (!ns.length) return;
  const L = document.createElement("div"); L.className = "snl"; d.append(L);
  for (const n of ns) {
    const m = document.createElement("div");
    m.className = "snote" + (n.mine ? " mine" : "") + (n.id < 0 ? " pending" : "");
    Object.assign(m.style, { left: n.x * 100 + "%", top: n.y * 100 + "%", width: Math.max(n.w * 100, 2) + "%", height: Math.max(n.h * 100, 2) + "%" });
    m.innerHTML = `<span class="sntab" title="${esc(n.title || "メモ")}">🗒 ${esc((n.title || n.body || "メモ").slice(0, 24))}</span>
      <div class="snpop memo-post" ${n.y > 0.6 ? 'style="top:auto;bottom:100%"' : ""}>
        <div class="row" style="gap:6px;align-items:baseline"><b class="grow">${esc(n.title || "（タイトルなし）")}</b>
          ${n.id < 0 ? `<span class="tag warn">未送信</span>` : ""}${n.mine ? (n.shared ? `<span class="tag">共有中</span>` : `<span class="tag gray">自分だけ</span>`) : `<span class="tag gray">みんなのメモ</span>`}</div>
        ${n.body ? `<div class="pre md small" style="margin-top:4px">${md(n.body)}</div>` : ""}
        ${n.mine ? `<div class="row end" style="gap:4px;margin-top:6px"><button class="ghost small" data-sne="${n.id}">編集</button><button class="ghost small" data-snd="${n.id}">削除</button></div>` : ""}
      </div>`;
    m.querySelector(".sntab").onclick = (e) => { e.stopPropagation(); L.querySelectorAll(".snote.open").forEach((x) => x !== m && x.classList.remove("open")); m.classList.toggle("open"); };
    m.querySelector(".snpop").onclick = (e) => e.stopPropagation();
    m.querySelector("[data-sne]")?.addEventListener("click", () => openNoteEditor(n));
    m.querySelector("[data-snd]")?.addEventListener("click", () => deleteNote(n));
    L.append(m);
  }
}
function redrawNotes() { (SV.els || []).forEach((d) => d._ok && drawNotes(d)); }
function setNoteMode(on) {
  if (on && !S.online) return toast("オンラインのときに使えます");
  SV.noteMode = on; $("#slidepanel")?.classList.toggle("notemode", on);
  const b = $("#sp-note"); b.classList.toggle("on", on); b.textContent = on ? "🗒 範囲を選ぶ" : "🗒";
  if (on) toast("ページ上をドラッグ（またはクリック）して、メモを付ける範囲を選んでください");
}
function bindNoteDraw(box) {
  let st = null;
  box.addEventListener("pointerdown", (e) => {
    if (!SV.noteMode) return;
    const pg = e.target.closest(".sp-pg"); if (!pg || e.target.closest(".snote")) return;
    e.preventDefault();
    const r = pg.getBoundingClientRect();
    const dr = document.createElement("div"); dr.className = "snote draft"; pg.append(dr);
    st = { pg, r, x0: (e.clientX - r.left) / r.width, y0: (e.clientY - r.top) / r.height, dr };
    box.setPointerCapture?.(e.pointerId);
  });
  box.addEventListener("pointermove", (e) => {
    if (!st) return;
    const x = Math.min(1, Math.max(0, (e.clientX - st.r.left) / st.r.width)), y = Math.min(1, Math.max(0, (e.clientY - st.r.top) / st.r.height));
    Object.assign(st, { x1: x, y1: y });
    Object.assign(st.dr.style, { left: Math.min(x, st.x0) * 100 + "%", top: Math.min(y, st.y0) * 100 + "%", width: Math.abs(x - st.x0) * 100 + "%", height: Math.abs(y - st.y0) * 100 + "%" });
  });
  const end = () => {
    if (!st) return;
    const s = st; st = null;
    let x = Math.min(s.x0, s.x1 ?? s.x0), y = Math.min(s.y0, s.y1 ?? s.y0), w = Math.abs((s.x1 ?? s.x0) - s.x0), h = Math.abs((s.y1 ?? s.y0) - s.y0);
    if (w < 0.02 && h < 0.02) { w = 0.16; h = 0.07; x = Math.max(0, Math.min(1 - w, x - w / 2)); y = Math.max(0, Math.min(1 - h, y - h / 2)); } // クリックだけなら小さな枠
    openNoteEditor({ fid: SV.fid, page: +s.pg.dataset.i, x, y, w, h, title: "", body: "", shared: true }, () => { s.dr.remove(); if (!S.settings.noteStay && SV.noteMode) setNoteMode(false); });
  };
  box.addEventListener("pointerup", end); box.addEventListener("pointercancel", () => { st?.dr.remove(); st = null; });
}
function openNoteEditor(n, onClose) {
  const isNew = n.id == null;
  const d = dialog(`<h3>${isNew ? "スライドにメモを付ける" : "スライドのメモを編集"}</h3>
    <p class="small muted">${esc(fileTitle(fileInfo(n.fid || SV.fid), n.page))}</p>
    <input id="snt" placeholder="タイトル（省略可）" value="${esc(n.title || "")}" style="width:100%">
    <textarea id="snb" rows="6" placeholder="メモ（Markdown 可）" style="width:100%;margin-top:6px">${esc(n.body || "")}</textarea>
    <label class="small row" style="gap:6px;margin-top:6px"><input type="checkbox" id="sns" ${n.shared !== false ? "checked" : ""}> みんなに共有する（外すと自分だけ）</label>
    ${isNew ? `<label class="small row muted" style="gap:6px;margin-top:2px"><input type="checkbox" id="snst" ${S.settings.noteStay ? "checked" : ""}> 続けて付ける（閉じてもメモモードのまま。次回も同じ）</label>` : ""}
    <div class="row end" style="gap:6px;margin-top:10px"><button id="snc">やめる</button><button class="primary" id="snok">保存</button></div>`);
  let closed = false;
  const fin = () => { if (closed) return; closed = true; const st = $("#snst", d); if (st && st.checked !== !!S.settings.noteStay) { S.settings.noteStay = st.checked; save(LS.set, S.settings); } onClose?.(); };
  const close = () => { d.close(); fin(); };
  $("#snc", d).onclick = close;
  d.addEventListener("close", fin, { once: true });
  $("#snt", d).focus();
  $("#snok", d).onclick = async () => {
    const v = { title: $("#snt", d).value.trim(), body: $("#snb", d).value, shared: $("#sns", d).checked };
    if (!v.title && !v.body.trim()) return toast("タイトルかメモを書いてください");
    try {
      const list = (S.snotes[n.fid] ||= []);
      if (isNew) {
        const tmp = -Date.now(), payload = { fid: n.fid, page: n.page, x: n.x, y: n.y, w: n.w, h: n.h, ...v, tmp };
        const r = await call("POST", "/api/slidenote", payload);
        if (!r.queued) list.push({ ...payload, id: r.id, mine: true, at: Date.now() });
      } else if (n.id < 0) { // まだ送れていないメモ → 保管中の内容を書き換える
        const it = (await OB.all()).find((y) => y.kind === "api" && y.body?.tmp === n.id);
        if (it) { Object.assign(it.body, v); await OB.put(it); }
        Object.assign(n, v);
      } else { await call("PUT", "/api/slidenote", { id: n.id, ...v }); Object.assign(n, v); }
      close(); redrawNotes(); toast("スライドにメモを付けました");
    } catch (e) { toast("保存できません: " + e.message); }
  };
}
async function deleteNote(n) {
  if (!confirm("このメモを削除しますか？")) return;
  try {
    if (n.id < 0) { const it = (await OB.all()).find((y) => y.kind === "api" && y.body?.tmp === n.id); if (it) await OB.del(it.k); obUpdate(); }
    else await call("DELETE", "/api/slidenote?id=" + n.id);
    S.snotes[n.fid] = (S.snotes[n.fid] || []).filter((x) => x !== n); redrawNotes();
  } catch (e) { toast("削除できません: " + e.message); }
}
// 背景と同じ色（白地に白文字など）で見えなくなっている文字を、灰色で上書きして見えるようにする
async function fixInvisible(page, ctx, vp, lib) {
  const tc = await page.getTextContent(); let n = 0;
  for (const it of tc.items) {
    if (!it.str || !it.str.trim() || n > 1500) continue;
    const tr = lib.Util.transform(vp.transform, it.transform);
    if (Math.abs(tr[1]) > 0.01 || Math.abs(tr[2]) > 0.01) continue;
    const fh = Math.hypot(tr[2], tr[3]), w = it.width * vp.scale;
    if (fh < 5 || w < 3) continue;
    const x0 = Math.max(0, Math.floor(tr[4])), y0 = Math.max(0, Math.floor(tr[5] - fh * 0.85)), ww = Math.min(ctx.canvas.width - x0, Math.ceil(w)), hh = Math.min(ctx.canvas.height - y0, Math.ceil(fh));
    if (ww < 3 || hh < 3) continue;
    const px = ctx.getImageData(x0, y0, ww, hh).data; let uni = true;
    for (let i = 4; i < px.length; i += 4) { if (Math.abs(px[i] - px[0]) + Math.abs(px[i + 1] - px[1]) + Math.abs(px[i + 2] - px[2]) > 12) { uni = false; break; } }
    if (!uni) continue;
    n++;
    ctx.save(); ctx.font = `${fh}px sans-serif`; const mw = ctx.measureText(it.str).width || 1;
    ctx.translate(tr[4], tr[5]); ctx.scale(w / mw, 1);
    const lum = (px[0] * 299 + px[1] * 587 + px[2] * 114) / 1000;
    ctx.fillStyle = lum > 128 ? "#8a8a8a" : "#b0b0b0"; ctx.fillText(it.str, 0, 0); ctx.restore();
  }
}
async function searchAllUi() { // 全科目のスライド・資料から探して一覧
  const box = $("#sp-qhits"), q = $("#sp-q").value.trim(); SV.query = q.toLowerCase();
  $("#sp-qc").textContent = "検索中…";
  const hs = await searchAllSlides(q);
  $("#sp-qc").textContent = hs.length ? `${hs.length} 件` : "見つかりません";
  box.hidden = !hs.length;
  box.innerHTML = hs.map((h, i) => { const f = fileInfo(h.f); return `<button class="gitem" data-qh="${i}"><span class="gnum">${esc(f.g && f.g !== "slides" ? groupName(f.g) + "・" : "")}${esc(f.subject || h.subject)}</span><span class="small grow">${esc((f.lec ? f.lec + " " : "") + f.name.split("/").pop())} p.${h.p}<br><span class="muted">${esc(h.s)}</span></span></button>`; }).join("");
  box.querySelectorAll("[data-qh]").forEach((b) => (b.onclick = () => { const h = hs[+b.dataset.qh]; box.hidden = true; goSlide(h.f, h.p); }));
}
// ---- スライド内の文字検索
async function pageTexts(fid) {
  if (SV.texts.has(fid)) return SV.texts.get(fid);
  const { doc } = await getDoc(fid), out = [];
  for (let i = 1; i <= doc.numPages; i++) out.push((await (await doc.getPage(i)).getTextContent()).items.map((x) => x.str).join(" ").toLowerCase());
  SV.texts.set(fid, out); return out;
}
function markHits(root) {
  const q = (SV.query || "").toLowerCase();
  (root ? [root] : SV.els || []).forEach((d) => d.querySelectorAll?.(".textLayer").forEach((tl) => (tl._spans || []).forEach((s) => s.classList.toggle("hit", !!q && s.textContent.toLowerCase().includes(q)))));
}
async function searchSlides(dir, fresh) {
  const q = $("#sp-q").value.trim().toLowerCase(), c = $("#sp-qc"); SV.query = q; markHits();
  if (!q) { c.textContent = ""; return; }
  c.textContent = "検索中…";
  const texts = await pageTexts(SV.fid), hits = texts.map((t, i) => (t.includes(q) ? i + 1 : 0)).filter(Boolean);
  if (!hits.length) { c.textContent = "見つかりません"; return; }
  let target;
  if (dir > 0) target = hits.find((p) => p > SV.page - (fresh && hits.includes(SV.page) && SV.q0 !== q ? 1 : 0)) ?? hits[0];
  else target = [...hits].reverse().find((p) => p < SV.page) ?? hits[hits.length - 1];
  SV.q0 = q; goPage(target);
  c.textContent = `${hits.indexOf(target) + 1} / ${hits.length} 件のページ`;
}
function releasePg(d) { if (d._ok) { d.replaceChildren(); d._ok = false; } } // 遠くのページはメモリ節約のため破棄
async function openSlideTab() {
  const fi = fileInfo(SV.fid);
  if (isTable(fi)) { // 表は、表のまま別タブに（読み取り専用）
    const t = SV.tables.get(SV.fid + ":ok"); if (!t) return;
    const w = window.open("", "_blank"); if (!w) return;
    const sh = t.sheets[SV.tsheet || 0];
    w.document.write(`<!doctype html><meta charset="utf-8"><title>${esc(fi.name)} - ${esc(sh.name)}</title><style>body{font:13px sans-serif;margin:8px}table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:2px 6px;white-space:pre-wrap;vertical-align:top}th{background:#f3f3f3}</style>
      <h3>${esc(fi.name)} / ${esc(sh.name)}</h3><table>${sh.rows.map((r, i) => `<tr><th>${i + 1}</th>${r.map((x) => `<td>${esc(x)}</td>`).join("")}</tr>`).join("")}</table>`);
    w.document.close(); return;
  }
  if (fi?.src && !inApp(fi, SV.page)) { window.open(fi.src + "#page=" + SV.page, "_blank", "noopener"); return; }
  const w = window.open("", "_blank"); // ポップアップブロック回避のため先に開く
  try {
    const { bytes } = await getDoc(SV.fid);
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    if (w) w.location.href = url + "#page=" + SV.page; else location.href = url + "#page=" + SV.page;
  } catch (e) { if (w) w.close(); toast("開けません: " + e.message); }
}
const fileTitle = (f, pg) => `${f.lec ? f.lec + " " : ""}${f.name.split("/").pop()} ${pl(f.id, pg)}`;
// ---- 表示中のページへの参照つきメモを、そのまま投稿する（タイトルはページに書いてある文字の一部。足したいことはあとで編集）
const memoQ = () => (S.online ? SV.target?.q || SV.q || S.session?.qs?.[S.session.i] || null : null);
async function pageTitle(fid, page) { // ページ内でいちばん大きい文字（見出し）を中心に、そのまま引用
  const f = fileInfo(fid);
  if (isTable(f)) { // 表: 選んだセルの文字（空なら同じ行の文字）
    if (!isCell(page)) return "";
    const t = SV.tables.get(fid + ":ok"), { s, r, c } = cellOf(page), row = t?.sheets?.[s]?.rows?.[r] || [];
    return String(row[c] || row.filter(Boolean).join(" / ") || "").replace(/\s+/g, " ").slice(0, 40);
  }
  if (!f || !inApp(f, page)) return "";
  try {
    const { doc } = await getDoc(fid);
    const items = (await (await doc.getPage(page)).getTextContent()).items.filter((x) => x.str && x.str.trim());
    if (!items.length) return "";
    const hmax = Math.max(...items.map((x) => x.height || 0));
    const i0 = Math.max(0, items.findIndex((x) => (x.height || 0) >= hmax * 0.95)); // 見出し（最大の文字）の位置
    let t = "";
    for (let i = i0; i < items.length && t.length < 40; i++) {
      if (i > i0 && (items[i].height || 0) < hmax * 0.6 && t.length >= 6) break; // 小さい文字に変わったら見出しは終わり
      t += (t && /[A-Za-z0-9]$/.test(t) && /^[A-Za-z0-9]/.test(items[i].str.trim()) ? " " : "") + items[i].str.trim();
    }
    t = t.replace(/\s+/g, " ").trim();
    if (t.length < 4) t = items.map((x) => x.str.trim()).join(" ").replace(/\s+/g, " ").slice(0, 40);
    return t.slice(0, 40);
  } catch (e) { return ""; }
}
async function memoFromPage() {
  const q = memoQ(), fid = SV.fid, page = SV.page, f = fileInfo(fid);
  if (isTable(f) && !isCell(page)) return toast("表のセルを選んでから押してください");
  if (!q || !f) return toast("この問題が選ばれていません");
  const dup = (S.mposts || []).find((m) => m.mine && m.qid === q.id && (m.refs || []).some((r) => r.t === "slide" && r.file === fid && +r.page === page));
  if (dup) return toast("このページのメモはすでに追加済みです（問題の画面のメモ欄で編集できます）");
  const btn = $("#sp-memo"); btn.disabled = true;
  try {
    const title = (await pageTitle(fid, page)) || fileTitle(f, page);
    const ref = { t: "slide", id: fid, file: fid, page, subject: f.subject, title: fileTitle(f, page) };
    // サーバーが受け付けないときは、端末に保管して表示し、あとで送る
    const tempId = -Date.now(), res = await memoSaveOrQueue("POST", { qid: q.id, subject: q.subject, title, body: "", refs: [ref], shared: true }, tempId);
    (S.mposts ||= []).unshift({ id: res.queued ? tempId : res.r.id, qid: q.id, subject: q.subject, title, body: "", refs: [ref], shared: true, mine: true, at: now(), updated: now(), _open: false, _pending: !!res.queued });
    const box = $("#memobox"); if (box && box.innerHTML && S.session?.qs?.[S.session.i]?.id === q.id) mountMemo(box, q);
    if (!res.queued) toast(`メモに追加しました（みんなに共有）：「${title}」。問題の画面のメモ欄で編集できます`);
  } catch (e) { toast("追加できません: " + e.message); }
  finally { btn.disabled = false; }
}
async function pinSlide() {
  // 回答前の問題にも関連付けられる（その場合は候補を出し直さない＝答えのネタばれ防止）
  const q = memoQ(); if (!q) return toast("関連付ける問題がありません（問題を表示してから押してください）");
  const reopen = () => (SV.q && SV.q.id === q.id ? openSlides(SV.subject, q, true) : null);
  if (isTable(fileInfo(SV.fid)) && !isCell(SV.page)) return toast("表のセルを選んでから押してください");
  if (SV.target) { // 選択肢ごとの参考スライド（他科目のスライドもOK）
    const t = SV.target;
    try {
      await call("POST", "/api/optpin", { qid: q.id, opt: t.opt, file: SV.fid, page: SV.page });
      S.optpins[q.id + "|" + t.opt] = { qid: q.id, opt: t.opt, file: SV.fid, page: SV.page, by: S.user };
      SV.target = null; syncTarget(); drawOptBar(); toast(`選択肢 ${t.opt} の参考ページを ${pl(SV.fid, SV.page)} にしました`);
    } catch (e) { toast("登録できません: " + e.message); }
    return;
  }
  if (SV.g && SV.g !== "slides") { // 資料群ごとの関連ページ
    try {
      await call("POST", "/api/respin", { qid: q.id, g: SV.g, file: SV.fid, page: SV.page });
      (S.rpins ||= {})[q.id + "|" + SV.g] = { qid: q.id, g: SV.g, file: SV.fid, page: SV.page, by: S.user };
      toast(`この問題の「${groupName(SV.g)}」の関連ページを ${pl(SV.fid, SV.page)} にしました` + (fileInfo(SV.fid)?.st === "pages" && !inApp(fileInfo(SV.fid), SV.page) ? "（次の publish でアプリに取り込みます）" : ""));
      reopen();
    } catch (e) { toast("登録できません: " + e.message); }
    return;
  }
  try {
    await call("POST", "/api/slidepin", { qid: q.id, file: SV.fid, page: SV.page });
    S.pins[q.id] = { qid: q.id, file: SV.fid, page: SV.page, by: S.user };
    toast(`この問題の関連ページを ${pl(SV.fid, SV.page)} にしました` + (fileInfo(SV.fid)?.st === "pages" && !inApp(fileInfo(SV.fid), SV.page) ? "（次の publish でアプリに取り込みます）" : ""));
    reopen();
  } catch (e) { toast("登録できません: " + e.message); }
}

// ---------------------------------------------------------------- flashcards
function startCards(qs, subject) {
  if (!qs.length) { toast("該当する問題がありません"); return; }
  S.curSubject = subject || null;
  S.session = { cards: qs, i: 0, flipped: false, subject, known: 0, results: [] };
  renderCard();
}
function renderCard() {
  const s = S.session, q = s.cards[s.i];
  if (isW(q)) return renderWCard();
  S.view = "cards"; setTitle(`カード ${s.i + 1} / ${s.cards.length}`);
  const ans = q.options.filter((o) => q.answer.includes(o.id));
  const tf = (q.flags || []).includes("○×");
  const front = `<div class="face-label">問題（タップで裏返す）${s.seen ? "　<span class=\"tag gray\">答えを見た</span>" : ""}</div><div class="qhead">${tags(q)}</div>
    <div class="stem pre">${esc(q.stem)}</div>${imgsHtml(q)}
    ${q.options.length && !tf ? `<div class="small pre muted">${q.options.map((o) => `${o.id}. ${esc(o.text)}`).join("\n")}</div>` : ""}`;
  const back = `<div class="face-label">答え</div>
    ${ans.length ? `<div class="answer-big pre">${ans.map((o) => (tf ? esc(o.id) : `${esc(o.id)}. ${esc(o.text)}`)).join("\n")}</div>` : ""}
    ${ans.map((o) => (optExpl(q, o) ? `<div class="pre small">${esc(optExpl(q, o))}</div>` : "")).join("")}
    ${explainHtml(q)}`;
  app().innerHTML = `<div class="card flash" id="fc">${s.flipped ? back : front}</div>
   <div class="actions row">
     <button class="ghost" id="cedit" title="この問題を編集（問題画面と同じ内容。全員に反映）">✏ 編集</button>${s.flipped && hasSlides(q) ? `<button id="slb">スライド</button>` : ""}${s.flipped ? resButtons(q) : ""}
     ${s.flipped || s.seen ? `<button id="no" class="grow">まだ <kbd>1</kbd></button><button id="yes" class="grow">覚えた <kbd>2</kbd></button>` : ""}
     <button id="cnext" class="primary grow" title="問題 → 答え → 問題に戻る → 次の問題">${!s.flipped && !s.seen ? "答えを見る" : s.flipped ? "問題に戻る" : "次の問題"} <kbd>→</kbd></button>
   </div>`;
  $("#fc").onclick = (e) => { if (e.target.closest("a,button,img")) return; if (s.flipped) s.seen = true; s.flipped = !s.flipped; renderCard(); };
  $("#cedit").onclick = (e) => { e.stopPropagation(); openManual(q, renderCard); };
  bindSrc($("#fc"), q); bindImgs($("#fc"));
  const go = () => { s.i++; s.flipped = false; s.seen = false; if (s.i >= s.cards.length) renderCardsDone(); else renderCard(); };
  const mark = (ok) => {
    record(q, ok); s.results.push({ q, ok, picked: ok ? "カード○" : "カード×" });
    if (ok) s.known++;
    go();
  };
  // 「次へ」：問題 → 答え → 問題に戻る → 次の問題（記録はしない。まだ／覚えたで記録）。画面のタップは裏返すだけ
  $("#cnext").onclick = () => { if (s.flipped) { s.flipped = false; s.seen = true; renderCard(); } else if (s.seen) go(); else { s.flipped = true; renderCard(); } };
  $("#slb") && ($("#slb").onclick = () => { SV.g = "slides"; openSlides(q.subject, q); });
  bindResButtons(q);
  if (SV.open) { if (s.flipped && hasGroup(q, SV.g)) openSlides(q.subject, q, true); else if (!s.flipped) slidesNeutral(q.subject); }
  $("#yes") && ($("#yes").onclick = () => mark(true));
  $("#no") && ($("#no").onclick = () => mark(false));
}
// ---------------------------------------------------------------- 記述問題のカード（4段階で覚える）
// ①キーワードの数だけ目隠し → ②ヒント＋目隠し（なぞると外れる） → ③模範解答も出す → ④模範解答をクリックごとに少しずつ隠す（10回で全部）
function wParse(q) {
  const ex = String(q.explanation || "");
  const sec = (re) => { const m = ex.match(re); return m ? m[1].trim() : ""; };
  let model = sec(/【模範解答[^】]*】\s*([\s\S]*?)(?=\n\s*【(?:外せないキーワード|周辺知識|解説|正解例|ポイント)|$)/);
  if (!model) model = sec(/【解答】\s*([\s\S]*?)(?=\n\s*\n\s*【|$)/).replace(/^【(?:記述|模範解答[^】]*)】\s*/, "");
  if (!model) model = ex.replace(/^【解答】/, "").split(/\n\s*\n/)[0];
  const mode = q.wkm || "auto";
  if (Array.isArray(q.wk)) return { model: model.trim(), kws: q.wk.map((l) => wLine(l, mode)).filter(Boolean) }; // 手で直したキーワード
  const kwText = sec(/【外せないキーワード】\s*([\s\S]*?)(?=\n\s*【|$)/);
  const kws = [];
  for (let k of kwText.split(/[／\n]/).map((x) => x.trim()).filter(Boolean)) {
    const parts = k.split(/(?=[①-⑳])/).map((x) => x.trim()).filter(Boolean); // 「①…②…③…」は別々に
    for (const p of parts) kws.push(wHint(p, mode));
  }
  return { model: model.trim(), kws };
}
const W_MODES = [["auto", "自動（見出し＋かっこ・「＝」の後ろを隠す。ほかは最初の1字と字数）"], ["first", "最初の1字と字数"], ["len", "字数だけ"], ["none", "ヒントなし（全部隠す）"]];
function wLine(l, mode) { // 1行＝1キーワード。「見せる［隠す］見せる」の形なら［］の中だけ隠す。［］がなければヒントの出し方に従う
  l = String(l || "").trim(); if (!l) return null;
  const m = l.match(/^(.*?)[［\[](.+?)[］\]](.*)$/);
  return m ? { pre: m[1], ans: m[2], post: m[3], full: l, br: true } : wHint(l, mode);
}
const wToLine = (k) => (k.plain ? k.full : `${k.pre}［${k.ans}］${k.post}`);
function wHint(k, mode = "auto") { // キーワード → { pre: 見えるヒント, ans: 目隠しする答え, post }
  const lead = (k.match(/^[①-⑳]\s*/) || [""])[0], body = k.slice(lead.length);
  if (mode === "none") return { pre: lead, ans: body, post: "", full: k, plain: true };
  if (mode === "len") return { pre: lead + `${body.length}字：`, ans: body, post: "", full: k, plain: true };
  if (mode === "auto") {
  // 「宗教・倫理（プロライフ対プロチョイス）」のように短い見出し＋かっこ → 見出しがヒント、かっこの中を隠す
  let m = body.match(/^([^（(]{1,8})[（(](.+)[）)]\s*$/);
  if (m) return { pre: lead + m[1] + "（", ans: m[2], post: "）", full: k };
  m = body.match(/^([^＝=：:]{1,10})[＝=：:](.+)$/);
  if (m) return { pre: lead + m[1] + (/[＝=]/.test(body) ? "＝" : "："), ans: m[2], post: "", full: k };
  }
  // それ以外は「最初の1文字・字数・年号の有無」をヒントに、全体を隠す
  const yr = /(?:19|20)\d\d/.test(body) ? "・年号あり" : "";
  return { pre: lead + `「${body[0]}」から${body.length}字${yr}：`, ans: body, post: "", full: k, plain: true };
}
function wSegs(text) { // 模範解答を語に分ける（隠す単位）
  let segs;
  try { segs = [...new Intl.Segmenter("ja", { granularity: "word" }).segment(text)].map((x) => ({ t: x.segment, w: !!x.isWordLike })); }
  catch { segs = text.split(/(\s+|[、。，．・（）()「」『』：；!?！？\n])/).filter(Boolean).map((t) => ({ t, w: !/^(\s+|[、。，．・（）()「」『』：；!?！？\n])$/.test(t) })); }
  return segs;
}
function renderWCard() {
  const s = S.session, q = s.cards[s.i];
  if (!s.w || s.w.qid !== q.id) {
    const P = wParse(q), segs = wSegs(P.model);
    s.w = { qid: q.id, st: 0, P, segs, words: segs.map((x, i) => (x.w ? i : -1)).filter((i) => i >= 0), kwOpen: new Set(), hid: new Set(), step: 0, total: 10, done: false };
  }
  const w = s.w, P = w.P, nk = P.kws.length;
  // キーワードがない記述問題は ②③ の代わりにすぐ模範解答へ
  const stages = nk ? ["問題", "キーワードの数", "キーワードのヒント", "模範解答", "模範解答を少しずつ隠す"] : ["問題", "模範解答", "模範解答を少しずつ隠す"];
  const sn = nk ? w.st : [0, 3, 4][Math.min(w.st, 2)] ?? 4;
  S.view = "cards"; setTitle(`カード ${s.i + 1} / ${s.cards.length}`);
  const kwHtml = !nk || sn < 1 ? "" : sn === 1
    ? `<div class="wk-head">キーワード ${nk} つ</div><div class="wk-list">${P.kws.map(() => `<span class="wk-blind wk-bar"></span>`).join("")}</div>`
    : `<div class="wk-head">キーワード ${nk} つ <span class="small muted">（目隠しをなぞる・押すと答えが出ます）</span></div><ol class="wk-list wk-ol">${P.kws.map((k, i) =>
      `<li>${esc(k.pre)}<span class="wk-blind ${w.kwOpen.has(i) ? "open" : ""}" data-wk="${i}">${esc(k.ans)}</span>${esc(k.post)}</li>`).join("")}</ol>`;
  const modelHtml = sn < 3 ? "" : `<div class="wk-head" style="margin-top:12px">模範解答${sn === 4 ? ` <span class="small muted">（${Math.min(w.step, w.total)} / ${w.total}　隠れた語はなぞると戻ります）</span>` : ""}</div>
    <div class="wk-model">${w.segs.map((x, i) => (w.hid.has(i) ? `<span class="wk-hid" data-wh="${i}">${esc(x.t)}</span>` : esc(x.t))).join("").replace(/\n/g, "<br>")}</div>`;
  const end = w.done;
  app().innerHTML = `<div class="card flash wcard" id="fc">
      <div class="face-label">${end ? "問題（おわり）" : `記述カード ${stages.indexOf(stages[Math.min(w.st, stages.length - 1)]) + 1}/${stages.length}：${stages[Math.min(w.st, stages.length - 1)]}`}</div>
      <div class="qhead">${tags(q)}</div><div class="stem pre">${esc(q.stem)}</div>${imgsHtml(q)}
      ${end ? "" : kwHtml + modelHtml}
    </div>
    <div class="actions row">
      <button class="ghost" id="cedit" title="問題文・模範解答・キーワードを編集（問題画面と同じ内容。全員に反映）">✏ 編集</button>${hasSlides(q) ? `<button id="slb">スライド</button>` : ""}${resButtons(q)}
      ${end ? `<button id="wagain">もう一度</button><button id="no" class="grow">まだ <kbd>1</kbd></button><button id="yes" class="primary grow">覚えた <kbd>2</kbd></button>`
            : `<button id="wstep" class="grow" title="画面のクリックと同じ（キーワード → ヒント → 模範解答 → 少しずつ隠す）">${w.st === 0 ? "段階を進める" : sn === 4 && w.step >= w.total ? "おわる" : "段階を進める"} <kbd>Enter</kbd></button>`}
      <button id="wnext" class="primary grow" title="問題 → 模範解答 → 問題に戻る → 次の問題">${end ? "次の問題" : sn >= 3 ? "問題に戻る" : "模範解答を見る"} <kbd>→</kbd></button>
    </div>`;
  const reveal = (el) => { const i = +el.dataset.wk; if (!w.kwOpen.has(i)) { w.kwOpen.add(i); el.classList.add("open"); } };
  app().querySelectorAll("[data-wk]").forEach((el) => { el.onmouseenter = () => reveal(el); el.onclick = (e) => { e.stopPropagation(); reveal(el); }; });
  const unhide = (el) => { const i = +el.dataset.wh; if (w.hid.delete(i)) { w.total++; el.replaceWith(document.createTextNode(w.segs[i].t)); } };
  app().querySelectorAll("[data-wh]").forEach((el) => { el.onmouseenter = () => unhide(el); el.onclick = (e) => { e.stopPropagation(); unhide(el); }; });
  $("#fc").onclick = (e) => { if (!end && !e.target.closest("a,button,img")) wAdvance(); };
  bindSrc($("#fc"), q); bindImgs($("#fc"));
  $("#wstep") && ($("#wstep").onclick = wAdvance);
  $("#wnext").onclick = wNext;
  $("#wagain") && ($("#wagain").onclick = () => { s.w = null; renderWCard(); });
  $("#cedit").onclick = () => openManual(q, () => { const st = s.w?.st, step = s.w?.step; s.w = null; renderWCard(); if (st) { s.w.st = Math.min(st, s.w.P.kws.length ? 4 : 2); s.w.step = Math.min(step || 0, s.w.total); renderWCard(); } });
  $("#slb") && ($("#slb").onclick = () => { SV.g = "slides"; openSlides(q.subject, q); });
  bindResButtons(q);
  const mark = (ok) => { record(q, ok); s.results.push({ q, ok, picked: ok ? "カード○" : "カード×" }); if (ok) s.known++; s.i++; s.flipped = false; s.w = null; if (s.i >= s.cards.length) renderCardsDone(); else renderCard(); };
  $("#yes") && ($("#yes").onclick = () => mark(true));
  $("#no") && ($("#no").onclick = () => mark(false));
}
function wWeight(t) { // 隠されやすさ（ひらがな・記号＝1）
  const run = (re) => Math.max(0, ...(t.match(re) || []).map((x) => x.length));
  const kan = run(/[\u4E00-\u9FFF\u3400-\u4DBF々〆ヶ]+/g), kata = run(/[\u30A1-\u30FAー]+/g), num = run(/[0-9０-９]+/g), lat = run(/[A-Za-zＡ-Ｚａ-ｚ]+/g);
  let wt = 1;
  if (kan) wt = Math.max(wt, kan >= 2 ? 14 : 10);
  if (kata) wt = Math.max(wt, kata >= 5 ? 15 : 10);
  if (num) wt = Math.max(wt, num >= 3 ? 15 : 10);
  if (lat) wt = Math.max(wt, 6);
  return wt;
}
function wNext() { // 「次へ」：問題 → 模範解答 → 問題に戻る（おわり画面）→ 次の問題（記録はしない）
  const s = S.session, w = s?.w; if (!w) return;
  if (w.done) { s.i++; s.flipped = false; s.w = null; return s.i >= s.cards.length ? renderCardsDone() : renderCard(); }
  const sn = w.P.kws.length ? w.st : [0, 3, 4][Math.min(w.st, 2)];
  if (sn < 3) { w.st = w.P.kws.length ? 3 : 1; w.kwOpen = new Set(w.P.kws.map((_, i) => i)); return renderWCard(); }
  w.done = true; renderWCard();
}
function wAdvance() {
  const s = S.session, w = s?.w; if (!w || w.done) return;
  const last = w.P.kws.length ? 4 : 2;
  if (w.st < last) { w.st++; if (w.st === last) w.step = 0; return renderWCard(); }
  // ④ 模範解答を少しずつ隠す。ときどき一部が戻りながら、残り回数で全部隠れるペース
  if (w.step >= w.total) { w.done = true; return renderWCard(); }
  w.step++;
  const W = w.words, target = Math.min(W.length, Math.ceil((W.length * w.step) / w.total));
  if (w.step < w.total && w.hid.size > 3 && Math.random() < 0.6) {
    const back = [...w.hid].sort(() => Math.random() - 0.5).slice(0, 1 + Math.floor(Math.random() * Math.min(3, w.hid.size / 8)));
    back.forEach((i) => w.hid.delete(i));
  }
  // 隠す語は重みつきで選ぶ：漢字・カタカナ・数字はひらがなの約10倍（漢字2字以上・カタカナ5字以上・数字3桁以上はさらに高め）
  const vis = W.filter((i) => !w.hid.has(i)).map((i) => ({ i, wt: wWeight(w.segs[i].t) }));
  while (w.hid.size < target && vis.length) {
    let r = Math.random() * vis.reduce((a, x) => a + x.wt, 0), k = 0;
    while (k < vis.length - 1 && (r -= vis[k].wt) > 0) k++;
    w.hid.add(vis.splice(k, 1)[0].i);
  }
  renderWCard();
}
function renderCardsDone() {
  const s = S.session;
  setTitle("カード完了"); pushProgress();
  const miss = s.results.filter((r) => !r.ok).map((r) => r.q);
  app().innerHTML = `<div class="card center"><div class="verdict" style="font-size:26px">覚えた ${s.known} / ${s.cards.length}</div></div>
  <div class="row"><button class="primary" id="again" ${miss.length ? "" : "disabled"}>「まだ」のカードをもう一度</button>
  <button id="quiz">この範囲を問題で解く</button><button id="home">ホーム</button></div>`;
  $("#again").onclick = () => startCards(shuffle(miss), s.subject);
  $("#quiz").onclick = () => startQuiz(shuffle([...s.cards]).slice(0, S.settings.n), s.subject);
  $("#home").onclick = renderHome;
}

// ---------------------------------------------------------------- settings
function exUsers() {
  const set = new Set();
  for (const q of Object.values(S.byId)) for (const v of q.ex || []) if (v.by) set.add(v.by);
  return [...set].sort();
}
function renderSettings() {
  S.view = "settings"; setTitle("設定");
  const n = Object.keys(S.progress).length;
  app().innerHTML = `<div class="card"><b>${esc(S.user)}</b> でログイン中。
    ${S.api ? (S.online ? "進捗は同期サーバーに保存され、同じユーザー名ならどの端末でも共有されます。" : "同期サーバーに接続できていません（この端末に保存中。接続できたときにまとめて送ります）。") : "同期サーバーは未設定です（進捗はこの端末だけ）。"}
    <div class="row" style="margin-top:8px"><button id="switch">ユーザーを切り替え／ログアウト</button>${S.api ? `<button id="resync">今すぐ同期</button>` : ""}${S.online ? `<button id="chpin">PIN を変更</button>` : ""}</div></div>
    <div class="card"><b>進捗データ</b><p class="small muted">記録 ${n} 問。バックアップや手動の引っ越し用。</p>
    <div class="row"><button id="exp">書き出す（JSON）</button><button id="impb">読み込む</button><input type="file" id="imp" accept=".json" hidden></div></div>
    <div class="card"><b>出題の割合</b><p class="small muted">演習で、まだ解いていない問題（新出）と復習の問題を混ぜる割合。どちらかが足りないときは、もう一方で補います。</p>
      <select id="npct2">${mixOptions()}</select></div>
    <div class="card"><b>解説の表示</b><p class="small muted">同じ問題に複数のユーザーの解説があるときの表示方法（すべての問題に適用）。15文字以下のごく短い解説は、詳しい解説があればそちらを使います。</p>
      <div class="chips">${Object.entries(EX_MODES).map(([k, v]) => `<button class="chip ${S.settings.exMode === k ? "on" : ""}" data-exm="${k}">${v}</button>`).join("")}</div>
      <p class="small muted" style="margin-top:6px">${{ single: "選んだユーザーの解説だけを表示（その人の解説がなければ、いちばん新しく追加された解説）。",
        prefer: "選んだユーザーの解説を表示し、その下に他のユーザーの解説を目立たない色で並べます。", parallel: "すべてのユーザーの解説を、区切って並べます。" }[S.settings.exMode]}</p>
      <label class="field">優先するユーザー</label>
      <select id="exu"><option value="">自分 → ノートの持ち主 → 最新の順</option>${exUsers().map((u) => `<option ${u === S.settings.exUser ? "selected" : ""}>${esc(u)}</option>`).join("")}</select></div>
    <div class="card"><b>出題する問題の種類</b>
      <label class="small" style="display:block;margin-top:6px"><input type="checkbox" id="ruleqs" ${S.settings.ruleQs ? "checked" : ""}> 「見取り図」「検査」の表から機械的に作った問題も出す</label>
      <p class="small muted">ふだんは出しません。見取り図・検査・まとめなどの資料からは、AIが自然な問題に整えたオリジナル問題が publish のたびに追加されます（下の「オリジナル問題の自動生成」）。</p></div>
    ${S.online ? `<div class="card" id="aibox"></div><div class="card" id="resbox"></div><div class="card" id="qgenbox"></div><div class="card" id="probbox"></div>` : ""}
    <div class="card"><b>その他</b><div class="row" style="margin-top:8px"><button id="reset">この端末の進捗を消去</button></div></div>
    ${S.online ? `<div class="card">${advancedHtml()}</div>` : ""}
    <p class="small muted">データ更新: ${esc(S.index.built)}</p>`;
  $("#switch").onclick = () => { lsx.removeItem(LS.pw); ssx.removeItem(LS.pw); location.reload(); };
  app().querySelectorAll("[data-exm]").forEach((b) => (b.onclick = () => { S.settings.exMode = b.dataset.exm; save(LS.set, S.settings); renderSettings(); }));
  $("#npct2").onchange = (e) => { S.settings.newPct = +e.target.value; save(LS.set, S.settings); };
  $("#ruleqs").onchange = (e) => { S.settings.ruleQs = e.target.checked; save(LS.set, S.settings); };
  if (S.online) { renderAi(); renderResAssign(); renderQgen(); renderProblems(); }
  $("#exu").onchange = (e) => { S.settings.exUser = e.target.value; save(LS.set, S.settings); };
  if (S.online) { S._watch = null; renderWatch(); bindAdvanced(renderSettings); const det = app().querySelector("details.adv"); if (S._advOpen) det.open = true; det.ontoggle = () => (S._advOpen = det.open); }
  $("#chpin") && ($("#chpin").onclick = async () => {
    const pin = await askPin("change");
    if (pin !== null) { try { const t = await pinToken(pin, S.user); await call("POST", "/api/pin", { pin: t }); S.pin = t; lsx.setItem("mq.pin:" + S.user, t); toast("PIN を変更しました"); } catch (e) { toast("変更できません: " + e.message); } }
    renderSettings();
  });
  $("#resync") && ($("#resync").onclick = async () => { await connect(); toast(S.online ? "同期しました" : "接続できません"); renderSettings(); });
  $("#exp").onclick = () => {
    const blob = new Blob([JSON.stringify({ user: S.user, progress: S.progress, settings: S.settings }, null, 1)], { type: "application/json" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob);
    a.download = `med-quiz-progress-${S.user}-${new Date().toISOString().slice(0, 10)}.json`; a.click();
  };
  $("#impb").onclick = () => $("#imp").click();
  $("#imp").onchange = async (e) => {
    try {
      const d = JSON.parse(await e.target.files[0].text());
      for (const [k, v] of Object.entries(d.progress || {})) if (better(v, S.progress[k])) { S.progress[k] = v; S.dirty.add(k); }
      save(progKey(), S.progress); pushProgress(); toast("読み込みました"); renderSettings();
    } catch { toast("読み込めませんでした"); }
  };
  $("#reset").onclick = () => { if (confirm("この端末の進捗を消去します（同期サーバーの記録は残ります）。よろしいですか？")) { S.progress = {}; save(progKey(), {}); renderHome(); } };
}

// ---------------------------------------------------------------- AI の切り替え（持ち主だけ）
const AI_LABEL = { groq: "Groq（既定）", shaar: "Shaar（家のローカル LLM）", deepseek: "DeepSeek" };
async function renderAi() {
  const box = $("#aibox"); if (!box) return;
  let c; try { c = await call("GET", "/api/aicfg"); } catch (e) { box.hidden = true; return; }
  const can = !c.owner || c.owner === S.user;
  box.innerHTML = `<b>AI</b>
    <p class="small muted">AI 質問・不備の修正・publish 時の補修で使う AI。呼べないときは自動で Shaar・Groq → DeepSeek の順に切り替えます。
    Shaar は家の Tailscale の中だけなので、publish のとき（とサイトから届くよう公開したとき）だけ使われます。</p>
    <select id="ai-sel" ${can ? "" : "disabled"}>${Object.entries(AI_LABEL).map(([k, v]) =>
      `<option value="${k}" ${c.sel === k ? "selected" : ""}>${v}${c.avail.includes(k) ? "" : k === "shaar" ? "（サイトからは届かない）" : "（キー未設定）"}</option>`).join("")}</select>
    ${can ? "" : `<p class="small muted">切り替えはノートの持ち主だけができます</p>`}`;
  const sel = $("#ai-sel", box);
  if (can) sel.onchange = async () => {
    try { await call("PUT", "/api/aicfg", { sel: sel.value }); toast(`AI を ${AI_LABEL[sel.value]} にしました（publish のときにも使います）`); }
    catch (e) { toast("変更できません: " + e.message); renderAi(); }
  };
}

// ---------------------------------------------------------------- 資料の割当（資料群のフォルダ・ファイル → 科目。変えるとすぐ反映）
function renderResAssign() {
  const box = $("#resbox"); if (!box) return;
  const cat = S.res?.cat;
  if (!cat || !cat.files?.length) { box.innerHTML = `<b>資料の割当</b><p class="small muted">資料の一覧がまだありません（.env の SLIDES_ROOT / RESOURCES を設定して publish すると並びます）。</p>`; return; }
  const can = !S.res.owner || S.res.owner === S.user;
  S._rg = S._rg && cat.groups.some((g) => g.key === S._rg) ? S._rg : (cat.groups.find((g) => cat.files.some((f) => f.g === g.key)) || cat.groups[0]).key;
  S._ropen = S._ropen || new Set(); S._ronly = S._ronly || false;
  const g = S._rg, files = cat.files.filter((f) => f.g === g);
  const subjects = [...new Set([...(S.allSubjects || S.index.subjects).map((x) => x.name), ...Object.keys(S.subjects)])].sort((a, b) => a.localeCompare(b, "ja"));
  const eff = (f) => resEff(f.g, f.path, f.auto);
  const isUn = (f) => { const e = eff(f); return !e || (e !== "-" && !S.subjects[e]); };
  // フォルダの木
  const root = { name: "", path: "", dirs: new Map(), files: [] };
  for (const f of files) {
    const parts = f.path.split("/"); let node = root;
    for (let i = 0; i < parts.length - 1; i++) {
      const key = parts.slice(0, i + 1).join("/");
      if (!node.dirs.has(parts[i])) node.dirs.set(parts[i], { name: parts[i], path: key, dirs: new Map(), files: [] });
      node = node.dirs.get(parts[i]);
    }
    node.files.push(f);
  }
  const all = (n) => [...n.files, ...[...n.dirs.values()].flatMap(all)];
  const sel = (key, cur, autoLabel) => `<select data-ra="${esc(key)}" ${can ? "" : "disabled"}>
    <option value="">${esc(autoLabel)}</option>${subjects.map((n) => `<option ${n === cur ? "selected" : ""}>${esc(n)}</option>`).join("")}
    <option value="-" ${cur === "-" ? "selected" : ""}>使わない</option></select>`;
  const a = S.res.assign;
  const fileRow = (f, depth) => {
    const e = eff(f), cur = a[`${g}:${f.path}`];
    return `<div class="erow rrow" style="padding-left:${depth * 14}px"><span class="grow small">📄 ${esc(f.path.split("/").pop())} <span class="muted">${f.pages}p</span>
      ${e === "-" ? `<span class="tag gray">使わない</span>` : !e || !S.subjects[e] ? `<span class="tag warn">未割当</span>` : `<span class="tag">${esc(e)}</span>`}</span>
      ${sel(`${g}:${f.path}`, cur, f.auto ? `自動: ${f.auto}（${f.why || ""}）` : "自動: 決まらない")}</div>`;
  };
  const dirRow = (n, depth) => {
    const fs = all(n); if (S._ronly && !fs.some(isUn)) return "";
    const un = fs.filter(isUn).length, open = S._ropen.has(g + ":" + n.path), cur = a[`${g}:${n.path}/`];
    return `<div class="rdir"><div class="erow" style="padding-left:${depth * 14}px"><button class="ghost small wtog" data-rt="${esc(n.path)}">${open ? "▾" : "▸"} 📁 ${esc(n.name)}</button>
        <span class="grow small muted">${fs.length} 個${un ? `・<span class="warn">未割当 ${un}</span>` : ""}</span>${sel(`${g}:${n.path}/`, cur, "自動（ファイルごと）")}</div>
      ${open ? body(n, depth + 1) : ""}</div>`;
  };
  const body = (n, depth) => [...n.dirs.values()].sort((x, y) => x.name.localeCompare(y.name, "ja")).map((d) => dirRow(d, depth)).join("")
    + n.files.filter((f) => !S._ronly || isUn(f)).sort((x, y) => x.path.localeCompare(y.path, "ja")).map((f) => fileRow(f, depth)).join("");
  const nUn = files.filter(isUn).length;
  box.innerHTML = `<b>資料の割当</b>
    <p class="small muted">資料群のフォルダ・ファイルごとに、どの科目の資料にするかを選べます。自動の割当（フォルダ名・ファイル名・内容から推定）より優先します。
      <b>変えるとすぐサイトに反映</b>されます（publish 不要）。問題ごとの「自動の関連ページ」だけは、次の publish で計算し直します。${can ? "" : "<br>変更できるのはノートの持ち主だけです。"}</p>
    ${cat.groups.length > 1 ? `<div class="chips">${cat.groups.map((x) => `<button class="chip ${x.key === g ? "on" : ""}" data-rgk="${esc(x.key)}">${esc(x.name)}（${cat.files.filter((f) => f.g === x.key).length}）</button>`).join("")}</div>` : ""}
    <label class="small"><input type="checkbox" id="ronly" ${S._ronly ? "checked" : ""}> 科目が決まっていないものだけ表示（${nUn} 個）</label>
    <div class="rtree">${body(root, 0) || `<p class="small muted">表示するものがありません</p>`}</div>`;
  box.querySelectorAll("[data-rgk]").forEach((b) => (b.onclick = () => { S._rg = b.dataset.rgk; renderResAssign(); }));
  $("#ronly", box).onchange = (e) => { S._ronly = e.target.checked; renderResAssign(); };
  box.querySelectorAll("[data-rt]").forEach((b) => (b.onclick = () => { const k = g + ":" + b.dataset.rt; S._ropen.has(k) ? S._ropen.delete(k) : S._ropen.add(k); renderResAssign(); }));
  box.querySelectorAll("[data-ra]").forEach((el) => (el.onchange = async () => {
    el.disabled = true;
    try {
      const r = await call("PUT", "/api/resassign", { key: el.dataset.ra, subject: el.value });
      S.res.assign = r.assign || S.res.assign; applyRes();
      toast(el.value === "" ? "自動の割当に戻しました" : el.value === "-" ? "使わないようにしました" : `「${el.value}」の資料にしました（すぐ反映）`);
    } catch (e) { toast("変更できません: " + e.message); }
    renderResAssign();
  }));
}

// ---------------------------------------------------------------- オリジナル問題の自動生成（設定）
async function renderQgen() {
  const box = $("#qgenbox"); if (!box) return;
  let d; try { d = await call("GET", "/api/qgen"); } catch (e) { box.innerHTML = `<b>オリジナル問題の自動生成</b><p class="small muted">読み込めません: ${esc(e.message)}</p>`; return; }
  const own = S.contribOwner && S.contribOwner === S.user, cfg = d.cfg || {}, mats = d.materials || [];
  const subs = [...new Set([...(S.allSubjects || S.index.subjects).map((x) => x.name), ...mats.map((m) => m.subject)])];
  const prio = new Set(cfg.prio || []), nOf = (sj) => (cfg.n || {})[sj] ?? "";
  const open = S._qgOpen || {};
  box.innerHTML = `<b>オリジナル問題の自動生成</b>
    <p class="small muted">publish のたびに、資料（見取り図・検査・まとめ・スライドなど）から分野ごとに決めた数だけ、AIがオリジナル問題を作って追加します。
      どこから何回作ったかを記録し、同じ問題になりにくいよう、まだ使っていない部分を優先します。「優先」にした資料は選ばれやすくなります（他の資料からも満遍なく作ります）。
      ${own ? "" : "変更できるのはノートの持ち主だけです。"}</p>
    <div class="row" style="gap:6px;flex-wrap:wrap"><label class="small">既定（下で指定のない分野）<input id="qgdef" type="number" min="0" max="50" style="width:4.5em" value="${cfg.default || 0}" ${own ? "" : "disabled"}> 問／回</label></div>
    ${subs.map((sj) => { const ms = mats.filter((m) => m.subject === sj);
      return `<details class="qgsub" data-sj="${esc(sj)}" ${open[sj] ? "open" : ""}><summary><b>${esc(sj)}</b>
        <span class="small">　1回あたり <input type="number" min="0" max="50" style="width:4em" data-qgn="${esc(sj)}" value="${nOf(sj)}" placeholder="既定" ${own ? "" : "disabled"}> 問</span>
        <span class="small muted">　資料 ${ms.length}・生成済み ${ms.reduce((a, m) => a + m.made, 0)} 問</span></summary>
        ${ms.length ? `<table class="small qgt"><tr><th>優先</th><th>資料（シート・ファイル）</th><th>使った部分</th><th>作った数</th></tr>${ms.map((m) =>
          `<tr><td><input type="checkbox" data-qgp="${m.id}" ${prio.has(m.id) ? "checked" : ""} ${own ? "" : "disabled"}></td><td>${esc(m.name)}</td><td>${m.touched}/${m.chunks}</td><td>${m.made}</td></tr>`).join("")}</table>`
          : `<p class="small muted">資料の一覧は、次の publish のあとに表示されます。</p>`}</details>`; }).join("")}
    ${own ? `<div class="row end" style="margin-top:8px"><span class="small muted" id="qgst"></span><button class="primary" id="qgsave">保存（次の publish から反映）</button></div>` : ""}`;
  box.querySelectorAll("details.qgsub").forEach((x) => (x.ontoggle = () => { (S._qgOpen ||= {})[x.dataset.sj] = x.open; }));
  $("#qgsave", box) && ($("#qgsave", box).onclick = async () => {
    const n = {}; box.querySelectorAll("[data-qgn]").forEach((i) => { if (i.value !== "") n[i.dataset.qgn] = +i.value; });
    const pr = [...box.querySelectorAll("[data-qgp]")].filter((i) => i.checked).map((i) => i.dataset.qgp);
    try { await call("PUT", "/api/qgen", { n, default: +$("#qgdef", box).value || 0, prio: pr }); $("#qgst", box).textContent = "保存しました"; } catch (e) { toast("保存できません: " + e.message); }
  });
}
// ---------------------------------------------------------------- 読めなかった資料（Drive から取れない・壊れている）→ 取り直す
async function renderProblems() {
  const box = $("#probbox"); if (!box) return;
  let d; try { d = await call("GET", "/api/slideproblems"); } catch { box.hidden = true; return; }
  const own = S.contribOwner && S.contribOwner === S.user, items = d.items || [], rf = new Set((d.refetch || []).map((x) => x.pat));
  box.innerHTML = `<b>読み込めなかった資料</b>
    <p class="small muted">Drive から取れなかった・中身が壊れていた・文字が読めなかった資料です（前回の publish 時点）。「取り直す」を押すと、次の publish でそのファイルを Drive から取り直して読み直します
      （publish するPCで <code>./publish.sh --refetch "名前の一部"</code> としても同じです）。${own ? "" : "操作できるのはノートの持ち主だけです。"}</p>
    ${items.length ? items.map((x) => { const pat = x.file.split("/").pop();
      return `<div class="advrow"><div class="small"><b>${esc(x.subject)}</b> ${esc(x.file)}<br><span class="muted">${esc(x.why)}</span></div>
      ${own ? `<button class="small" data-rf="${esc(pat)}" data-on="${rf.has(pat) ? 1 : 0}">${rf.has(pat) ? "取り直し予約済み（取消）" : "取り直す"}</button>` : ""}</div>`; }).join("")
      : `<p class="small muted">ありません。</p>`}
    ${[...rf].filter((x) => !items.some((y) => y.file.endsWith(x))).length ? `<p class="small">取り直し予約: ${[...rf].map(esc).join("、")}</p>` : ""}
    ${own ? `<div class="row"><input id="rfp" class="grow" placeholder="一覧にないファイルも、名前の一部で取り直しを予約できます"><button class="small" id="rfadd">予約</button></div>` : ""}`;
  const set = async (pat, remove) => { try { await call("PUT", "/api/refetch", { pat, remove }); toast(remove ? "取り消しました" : "次の publish で取り直します"); renderProblems(); } catch (e) { toast("できません: " + e.message); } };
  box.querySelectorAll("[data-rf]").forEach((b) => (b.onclick = () => set(b.dataset.rf, b.dataset.on === "1")));
  $("#rfadd", box) && ($("#rfadd", box).onclick = () => { const v = $("#rfp", box).value.trim(); if (v) set(v, false); });
}

// ---------------------------------------------------------------- keys & nav
$("#nav-home").onclick = () => { // 問題・解説・カード・AI質問の最中なら、その科目の進捗ページへ戻る（スライドの関連問題一覧から来た場合は、その一覧へ）
  if (S.view === "quiz" && S.session?.back) return S.session.back();
  if (["quiz", "result", "cards", "ask"].includes(S.view) && S.curSubject && S.subjects[S.curSubject]) renderSubject(S.curSubject);
  else renderHome();
};
$("#nav-settings").onclick = renderSettings;
$("#nav-gloss").onclick = () => (GL.open ? glossClose() : glossOpen());
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && GL.open && !document.querySelector("dialog[open]")) { glossClose(); return; }
  if (["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName) || e.metaKey || e.ctrlKey || document.querySelector("dialog[open]")) return;
  if (e.key === "/" && !$("#nav-gloss").hidden) { e.preventDefault(); GL.open ? glossClose() : glossOpen(); return; }
  if (GL.open && e.target.closest?.("#gdraw")) return;
  const s = S.session;
  if (S.view === "quiz" && s) {
    const q = s.qs[s.i];
    if (e.key === "Enter") { e.preventDefault(); if (isW(q)) { if (!s.answered) { s.answered = true; renderQuestion(); } } else s.answered ? next() : submit(); return; }
    if (e.key.toLowerCase() === "h" && !s.answered && q.hint) { s.hint = true; renderQuestion(); return; }
    const k = e.key.toLowerCase();
    if ((q.flags || []).includes("○×") && (k === "o" || k === "x")) { choose(k === "o" ? "○" : "×"); return; }
    const L = "abcdefghijklmnopqrstuvwxyz";
    const idx = L.indexOf(k) >= 0 ? L.indexOf(k) : "123456789".indexOf(k);
    if (idx >= 0 && q.options[idx]) choose(q.options[idx].id);
  } else if (S.view === "cards" && s && s.w && isW(s.cards[s.i])) { // 記述カード：Enter/Space で次の段階、終わったら 1/2
    if ((e.key === "Enter" || e.key === " ") && !s.w.done) { e.preventDefault(); wAdvance(); }
    if (e.key === "ArrowRight") { e.preventDefault(); wNext(); }
    if (s.w.done && e.key === "1") $("#no")?.click();
    if (s.w.done && e.key === "2") $("#yes")?.click();
  } else if (S.view === "cards" && s) {
    if (e.key === " ") { e.preventDefault(); if (s.flipped) s.seen = true; s.flipped = !s.flipped; renderCard(); }
    if (e.key === "ArrowRight" || e.key === "Enter") { e.preventDefault(); $("#cnext")?.click(); }
    if ((s.flipped || s.seen) && e.key === "1") $("#no")?.click();
    if ((s.flipped || s.seen) && e.key === "2") $("#yes")?.click();
  }
});

// ---------------------------------------------------------------- 単語帳（全員共通の用語集。略語・病名・薬剤・制度・検査など）
// いつでも 📖 または「/」で横に開いて、その場で検索できる。問題の解説の下には、その問題に出てくる語をひとことの説明つきで並べる。
const GL = { open: false, q: "", kind: "", sel: null, edit: null };
const GL_KINDS = ["略語", "病名", "症候", "検査", "物質", "薬剤", "制度", "指標", "その他"];
const glossLive = () => (S.gloss || []).filter((g) => !g.deleted && g.term);
const glossCacheKey = () => "mq.gloss";
function glossLoadCache() { try { if (!S.gloss) { const x = JSON.parse(lsx.getItem(glossCacheKey()) || "null"); if (Array.isArray(x)) { S.gloss = x; glossChanged(false); } } } catch {} }
function glossSaveCache() { try { lsx.setItem(glossCacheKey(), JSON.stringify((S.gloss || []).filter((g) => !g._pending))); } catch {} }
async function pullGloss() {
  const r = await call("GET", "/api/gloss");
  S.gloss = r.items || [];
  glossSaveCache();
  try { for (const x of await OB.all()) if (x.kind === "api" && x.path.startsWith("/api/gloss")) replayApi(x); } catch {}
  glossChanged();
}
function glossChanged(redraw = true) {
  S.glossV = (S.glossV || 0) + 1;
  if (!redraw) return;
  if (GL.open) glossDraw();
  const qb = $("#qgloss"); const s = S.session;
  if (qb && S.view === "quiz" && s?.answered) drawQGloss(qb, s.qs[s.i]);
}
// ---- 文章の中から単語帳の語を探す（長い語を優先。英字の略語は単語の切れ目で、大文字小文字を区別）
function glossIndex() {
  if (S._gi?.v === S.glossV) return S._gi;
  const names = [];
  for (const g of glossLive()) for (const n of [g.term, ...(g.aliases || []), ...(String(g.en || "").length >= 4 ? [g.en] : [])]) {
    const t = String(n || "").trim(); if (t.length < 2) continue;
    if (/^[\x20-\x7e]+$/.test(t)) {
      const ci = t.length > 5 && t === t.toLowerCase();
      names.push({ g, t, re: new RegExp(`(?<![A-Za-z0-9])${t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?![A-Za-z0-9])`, ci ? "gi" : "g") });
    } else names.push({ g, t, re: null });
  }
  names.sort((a, b) => b.t.length - a.t.length);
  return (S._gi = { v: S.glossV, names });
}
function glossFind(text) { // → [{g, pos}]（文中の出てくる順）
  const T = String(text || ""); if (!T) return [];
  const taken = [], hits = new Map();
  const free = (a, b) => !taken.some(([x, y]) => a < y && x < b);
  for (const n of glossIndex().names) {
    const add = (i, len) => { if (!free(i, i + len)) return; taken.push([i, i + len]); if (!hits.has(n.g.id) || hits.get(n.g.id).pos > i) hits.set(n.g.id, { g: n.g, pos: i }); };
    if (n.re) { n.re.lastIndex = 0; let m; while ((m = n.re.exec(T))) add(m.index, m[0].length); }
    else { let i = T.indexOf(n.t); while (i >= 0) { add(i, n.t.length); i = T.indexOf(n.t, i + n.t.length); } }
  }
  return [...hits.values()].sort((a, b) => a.pos - b.pos);
}
const qText = (q) => [q.stem, ...(q.options || []).map((o) => o.text + " " + (typeof optExpl === "function" ? optExpl(q, o) : o.expl || "")), q.explanation || "", q.hint || ""].join("\n");
function drawQGloss(box, q) { // 解説の下：この問題に出てくる語（ひとことは開かなくても見える）
  if (!box || !q) return;
  const hs = glossFind(qText(q));
  box.innerHTML = hs.length ? `<div class="qgloss"><div class="small muted">📖 この問題に出てくる語（${hs.length}）</div><div class="gchips">${hs.map(({ g }) =>
    `<button class="gchip" data-gl="${esc(g.id)}" title="${esc(g.term + (g.en ? `（${g.en}）` : "") + "：" + (g.short || ""))}"><b>${esc(g.term)}</b>${g.en ? `<i class="gd-en">${esc(g.en)}</i>` : ""}<span>${esc(g.short || "")}</span></button>`).join("")}</div></div>` : "";
  box.querySelectorAll("[data-gl]").forEach((b) => (b.onclick = () => glossOpen({ id: b.dataset.gl })));
}
// ---- 横に開く単語帳
function glossOpen(o = {}) {
  let d = $("#gdraw");
  if (!d) {
    d = document.createElement("aside"); d.id = "gdraw"; d.setAttribute("aria-label", "単語帳");
    d.innerHTML = `<div class="gd-head"><b class="grow">📖 単語帳</b><button class="ghost small" id="gd-new" title="新しい語を足す">＋ 語を足す</button><button class="ghost small" id="gd-x" title="閉じる（Esc）">✕</button></div>
      <input id="gd-q" type="search" placeholder="略語・病名・薬剤・制度…で検索" autocomplete="off">
      <div class="gd-kinds" id="gd-kinds"></div><div class="gd-body" id="gd-body"></div>`;
    document.body.appendChild(d);
    $("#gd-x").onclick = glossClose;
    $("#gd-new").onclick = () => glossEdit({ term: GL.q });
    $("#gd-q").oninput = (e) => { GL.q = e.target.value; GL.sel = null; GL.edit = null; glossDraw(); };
    $("#gd-q").onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) { const f = $("#gd-body [data-gsel]"); f && f.click(); } };
  }
  d.hidden = false; GL.open = true;
  d.style.setProperty("--gtop", ($("header.top")?.offsetHeight || 52) + "px");
  d.classList.toggle("left", document.body.classList.contains("sp-side")); // スライドが右に出ているときは左に
  if (o.id) { GL.sel = o.id; GL.edit = null; } else if (o.q != null) { GL.q = o.q; GL.sel = null; }
  $("#gd-q").value = GL.q;
  glossDraw();
  if (!o.id) setTimeout(() => { $("#gd-q").focus(); $("#gd-q").select(); }, 0);
}
function glossClose() { const d = $("#gdraw"); if (d) d.hidden = true; GL.open = false; }
const glossNorm = (t) => String(t || "").normalize("NFKC").toLowerCase().replace(/\s+/g, "");
function glossSearch(q, kind) {
  const n = glossNorm(q), xs = glossLive().filter((g) => !kind || g.kind === kind);
  if (!n) return xs.sort((a, b) => a.term.localeCompare(b.term, "ja"));
  const score = (g) => {
    const names = [g.term, g.en || "", ...(g.aliases || [])].filter(Boolean).map(glossNorm);
    if (names.some((x) => x === n)) return 0;
    if (names.some((x) => x.startsWith(n))) return 1;
    if (names.some((x) => x.includes(n))) return 2;
    if (glossNorm(g.short + " " + (g.tags || []).join(" ")).includes(n)) return 3;
    if (glossNorm(g.body).includes(n)) return 4;
    return 9;
  };
  return xs.map((g) => [score(g), g]).filter(([s]) => s < 9).sort((a, b) => a[0] - b[0] || a[1].term.length - b[1].term.length).map(([, g]) => g);
}
function glossDraw() {
  const body = $("#gd-body"); if (!body) return;
  const all = glossLive();
  $("#gd-kinds").innerHTML = [["", "すべて"], ...GL_KINDS.filter((k) => all.some((g) => g.kind === k)).map((k) => [k, k])]
    .map(([k, l]) => `<button class="chip small ${GL.kind === k ? "on" : ""}" data-gk="${esc(k)}">${esc(l)}</button>`).join("");
  $("#gd-kinds").querySelectorAll("[data-gk]").forEach((b) => (b.onclick = () => { GL.kind = b.dataset.gk; GL.sel = null; GL.edit = null; glossDraw(); }));
  if (GL.edit) return glossDrawEdit(body);
  const g = GL.sel && (S.gloss || []).find((x) => x.id === GL.sel);
  if (g) return glossDrawEntry(body, g);
  const xs = glossSearch(GL.q, GL.kind);
  body.innerHTML = !S.gloss ? `<p class="small muted">読み込み中…（サーバーにつながると表示されます）</p>`
    : xs.length ? `<div class="small muted">${xs.length} 語${GL.q ? "" : "（五十音・ABC順）"}</div>` + xs.slice(0, 300).map((g) =>
      `<button class="gd-item" data-gsel="${esc(g.id)}"><span class="gd-term">${esc(g.term)}</span>${g.en ? `<i class="gd-en">${esc(g.en)}</i>` : ""}${g.kind ? `<span class="tag gray">${esc(g.kind)}</span>` : ""}${g._pending ? `<span class="tag">未送信</span>` : ""}<span class="gd-short">${esc(g.short || "")}</span></button>`).join("")
    : `<p class="small muted">見つかりません。${GL.q ? `<button class="ghost small" id="gd-add2">「${esc(GL.q)}」を足す</button>` : ""}</p>`;
  body.querySelectorAll("[data-gsel]").forEach((b) => (b.onclick = () => { GL.sel = b.dataset.gsel; glossDraw(); body.scrollTop = 0; }));
  $("#gd-add2") && ($("#gd-add2").onclick = () => glossEdit({ term: GL.q }));
}
const glossCurQ = () => (S.view === "quiz" && S.session ? S.session.qs[S.session.i] : null);
function glossDrawEntry(body, g) {
  const names = [g.term, ...(g.aliases || [])];
  const has = (t) => names.some((n) => n.length >= 2 && String(t || "").includes(n));
  const memos = (S.mposts || []).filter((m) => has(memoTitle(m)) || has(m.body)).slice(0, 8);
  body.innerHTML = `<button class="ghost small" id="gd-back">‹ 一覧へ</button>
    <div class="gd-entry"><div class="gd-title">${esc(g.term)}${g.en ? ` <i class="gd-en">${esc(g.en)}</i>` : ""} ${g.kind ? `<span class="tag gray">${esc(g.kind)}</span>` : ""}${g._pending ? `<span class="tag">未送信</span>` : ""}</div>
      ${g.aliases?.length ? `<div class="small muted">別名・略語: ${g.aliases.map(esc).join("、")}</div>` : ""}
      <p class="gd-shortb">${esc(g.short || "")}</p>
      ${g.body ? `<div class="pre md small">${md(g.body)}</div>` : ""}
      ${g.tags?.length ? `<div class="small muted">分野: ${g.tags.map(esc).join("、")}</div>` : ""}
      ${g.refs?.length ? `<div class="gd-sec">参照</div><div class="mrefs">${g.refs.map((r, i) => `<button class="chip small" data-gref="${i}">${typeof refIcon === "function" ? refIcon(r) : "🔗"} ${esc(r.title || r.t)}</button>`).join("")}</div>` : ""}
      ${memos.length ? `<div class="gd-sec">この語が出てくるメモ</div><div class="mrefs">${memos.map((m) => `<button class="chip small" data-gmemo="${m.id}">📝 ${esc(memoTitle(m))}</button>`).join("")}</div>` : ""}
      <div class="gd-sec">さらに調べる</div>
      <div class="row" style="gap:6px;flex-wrap:wrap"><button class="small" id="gd-qs">この語が出てくる問題</button><button class="small" id="gd-sl">スライド・資料を検索</button></div>
      <div id="gd-more"></div>
      <div class="row end" style="gap:6px;margin-top:10px"><button class="ghost small" id="gd-ed">✎ 直す</button><button class="ghost small" id="gd-del">削除</button></div></div>`;
  $("#gd-back", body).onclick = () => { GL.sel = null; glossDraw(); };
  body.querySelectorAll("[data-gref]").forEach((b) => (b.onclick = () => { const r = g.refs[+b.dataset.gref]; if (r?.t === "link") window.open(r.url, "_blank", "noopener"); else showRef(r, glossCurQ()); }));
  body.querySelectorAll("[data-gmemo]").forEach((b) => (b.onclick = () => showRef({ t: "memo", id: b.dataset.gmemo }, glossCurQ())));
  $("#gd-ed", body).onclick = () => glossEdit(g);
  $("#gd-del", body).onclick = async () => {
    if (!confirm(`「${g.term}」を単語帳から消しますか？（全員の単語帳から消えます）`)) return;
    try { await call("DELETE", "/api/gloss?id=" + encodeURIComponent(g.id)); g.deleted = true; glossSaveCache(); GL.sel = null; glossChanged(); }
    catch (e) { toast("消せません: " + e.message); }
  };
  $("#gd-qs", body).onclick = () => {
    const ids = new Set(); const xs = [];
    for (const q of Object.values(S.byId)) { if (ids.has(q.id) || (typeof ruleOk === "function" && !ruleOk(q))) continue; if (glossFind(qText(q)).some((h) => h.g.id === g.id)) { ids.add(q.id); xs.push(q); } }
    $("#gd-more", body).innerHTML = xs.length ? `<div class="small muted">${xs.length} 問${xs.length > 40 ? "（先頭40問）" : ""}</div>` + xs.slice(0, 40).map((q) =>
      `<button class="gd-item" data-gq="${esc(q.id)}"><span class="small muted">${esc(q.subject)}・${esc(q.label || "")}</span><span class="gd-short">${esc(String(q.stem || "").replace(/\s+/g, " ").slice(0, 70))}</span></button>`).join("") : `<p class="small muted">見つかりません</p>`;
    $("#gd-more", body).querySelectorAll("[data-gq]").forEach((b) => (b.onclick = () => openQuestion(b.dataset.gq)));
  };
  $("#gd-sl", body).onclick = async () => {
    const box = $("#gd-more", body); box.innerHTML = `<p class="small muted">検索中…</p>`;
    const hs = (await searchAllSlides(g.term)).slice(0, 30);
    box.innerHTML = hs.length ? hs.map((h, i) => `<button class="gd-item" data-gh="${i}"><span class="small muted">${esc(h.subject)}</span><span class="gd-short">${esc(fileTitle(fileInfo(h.f) || { name: "?" }, h.p))}<br><span class="muted">${esc(h.s || "")}</span></span></button>`).join("") : `<p class="small muted">見つかりません</p>`;
    box.querySelectorAll("[data-gh]").forEach((b) => (b.onclick = () => { const h = hs[+b.dataset.gh]; openSlideAt(h.f, h.p, glossCurQ()); }));
  };
}
function glossEdit(g) { GL.edit = { id: g.id || "", term: g.term || "", en: g.en || "", aliases: (g.aliases || []).join("、"), kind: g.kind || "", tags: (g.tags || []).join("、"), short: g.short || "", body: g.body || "", refs: [...(g.refs || [])] }; glossDraw(); }
function glossDrawEdit(body) {
  const e = GL.edit;
  body.innerHTML = `<button class="ghost small" id="gd-cancel">‹ やめる</button>
    <div class="gd-form"><b>${e.id ? "語を直す" : "新しい語"}</b>
    <label class="field">見出し語（必須）</label><input id="ge-term" value="${esc(e.term)}">
    <label class="field">英語（略語なら略さない正式名称）（必須）</label><input id="ge-en" value="${esc(e.en)}" placeholder="例: 胆道閉鎖症 → biliary atresia ／ AST → aspartate aminotransferase">
    <label class="field">別名・略語（「、」で区切る）</label><input id="ge-al" value="${esc(e.aliases)}">
    <label class="field">種類</label><select id="ge-kind"><option value=""></option>${GL_KINDS.map((k) => `<option ${k === e.kind ? "selected" : ""}>${k}</option>`).join("")}</select>
    <label class="field">ひとこと（問題の下にも出る短い説明）</label><input id="ge-short" value="${esc(e.short)}" maxlength="200">
    <label class="field">説明（任意・Markdown可）</label><textarea id="ge-body" rows="5">${esc(e.body)}</textarea>
    <label class="field">分野（「、」で区切る）</label><input id="ge-tags" value="${esc(e.tags)}" placeholder="例: 小児、肝胆膵">
    <label class="field">参照（メモ・スライド・AIの説明など）</label><div class="mrefs" id="ge-refs"></div><button class="ghost small" id="ge-addref">＋ 参照を追加</button>
    <div class="row end" style="margin-top:10px"><button class="primary" id="ge-save">保存</button></div></div>`;
  const keep = () => Object.assign(e, { term: $("#ge-term").value, en: $("#ge-en").value, aliases: $("#ge-al").value, kind: $("#ge-kind").value, short: $("#ge-short").value, body: $("#ge-body").value, tags: $("#ge-tags").value });
  const drawRefs = () => {
    $("#ge-refs").innerHTML = e.refs.map((r, i) => `<span class="chip small">${typeof refIcon === "function" ? refIcon(r) : "🔗"} ${esc(r.title || r.t)} <button class="ghost small" data-gx="${i}" title="外す">✕</button></span>`).join("") || `<span class="small muted">なし</span>`;
    $("#ge-refs").querySelectorAll("[data-gx]").forEach((b) => (b.onclick = () => { e.refs.splice(+b.dataset.gx, 1); drawRefs(); }));
  };
  drawRefs();
  $("#gd-cancel").onclick = () => { GL.edit = null; glossDraw(); };
  $("#ge-addref").onclick = () => { keep(); const q = glossCurQ() || { subject: SV.subject || S.curSubject || Object.keys(S.subjects)[0], id: "" }; addRef(q, (r) => { e.refs.push(r); drawRefs(); }); };
  $("#ge-save").onclick = async () => {
    keep();
    const term = e.term.trim(); if (!term) return toast("見出し語を入れてください");
    if (!e.en.trim()) return toast("英語（略語なら略さない正式名称）を入れてください");
    if (!e.short.trim()) return toast("ひとこと（概説）を入れてください");
    const split = (t) => String(t || "").split(/[、,，\n]/).map((x) => x.trim()).filter(Boolean);
    const dup = !e.id && glossLive().find((g) => glossNorm(g.term) === glossNorm(term));
    if (dup && !confirm(`「${dup.term}」はもうあります。別の語として足しますか？`)) return;
    const rec = { id: e.id || "u:" + Date.now().toString(36) + Math.random().toString(36).slice(2, 7), term, en: e.en.trim(), aliases: split(e.aliases), kind: e.kind, tags: split(e.tags), short: e.short.trim(), body: e.body, refs: e.refs };
    try {
      const r = await call("PUT", "/api/gloss", rec);
      if (!r?.queued) { const i = (S.gloss ||= []).findIndex((g) => g.id === rec.id); const x = { ...rec, src: "user", deleted: false }; if (i >= 0) S.gloss[i] = x; else S.gloss.push(x); glossSaveCache(); }
      GL.edit = null; GL.sel = rec.id; glossChanged(); toast(r?.queued ? "端末に保管しました（サーバーに送れるようになったら送ります）" : "保存しました");
    } catch (err) { toast("保存できません: " + err.message); }
  };
}

boot();
