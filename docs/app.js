// 医学クイズ — 暗号化された問題データをブラウザで復号して出題する。
// Worker（任意）があれば：ユーザー名で進捗を同期／不備報告とその場修正／AIに質問／AI補足。

const KIND = { past: "過去問", original: "オリジナル", written: "記述", disease: "見取り図", exam: "検査", lecture: "AI講義" };
const INTERVAL_DAYS = [0, 1, 2, 4, 8, 16, 32];
const LS = { pw: "mq.pw", user: "mq.user", set: "mq.settings.v1", oldProg: "mq.progress.v1" };
const ACCESS_SALT = "med-quiz-access-v1", ACCESS_ITER = 100000;

const S = {
  meta: null, key: null, index: null, subjects: {}, byId: {}, orig: {},
  user: "", access: "", pin: "", names: [], api: null, online: false,
  progress: {}, dirty: new Set(), all: {}, sups: [], qa: [], pins: {}, chats: {},
  settings: load(LS.set, { n: 5, kinds: {}, units: {} }),
  session: null, view: "lock",
};

// ---------------------------------------------------------------- utils
function load(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } }
function save(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} }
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
async function call(method, path, body, raw = false) {
  const r = await fetch(S.api + path, {
    method, body: body ? JSON.stringify(body) : undefined,
    headers: { "content-type": "application/json", "x-access": S.access, "x-user": encodeURIComponent(S.user), "x-pin": S.pin || "" },
  });
  if (raw) { if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.status); return r; }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}

// ---------------------------------------------------------------- boot / login
async function boot() {
  try { S.meta = await (await fetch("data/meta.json", { cache: "no-store" })).json(); }
  catch { app().innerHTML = `<div class="card">問題データ（data/meta.json）が見つかりません。publish.sh でビルドしてください。</div>`; return; }
  const pw = localStorage.getItem(LS.pw) || sessionStorage.getItem(LS.pw);
  const user = localStorage.getItem(LS.user);
  if (pw && user && (await unlock(pw, user, false))) return;
  renderLock();
}

async function unlock(pw, user, remember) {
  try {
    const key = await pbkdf2Key(pw);
    await open(S.meta.check, key);
    S.key = key;
  } catch { return false; }
  S.user = user.trim();
  localStorage.setItem(LS.user, S.user);
  if (remember) localStorage.setItem(LS.pw, pw); else sessionStorage.setItem(LS.pw, pw);
  S.index = await open(S.meta.index);
  const v = S.meta.build;
  await Promise.all(S.index.subjects.map(async (s) => {
    const b = await open(await (await fetch(`data/${s.file}?v=${v}`)).json());
    S.subjects[s.name] = b;
    for (const q of b.questions) { S.byId[q.id] = q; S.orig[q.id] = JSON.parse(JSON.stringify(q)); }
  }));
  // 端末内の進捗（旧形式からの引き継ぎを含む）
  S.progress = load(progKey(), null);
  if (!S.progress) { S.progress = load(LS.oldProg, {}); save(progKey(), S.progress); localStorage.removeItem(LS.oldProg); }
  S.api = S.index.api || null;
  if (S.api) { S.access = await accessToken(pw); await connect(); }
  $("#nav-home").hidden = false; $("#nav-settings").hidden = false;
  renderHome();
  return true;
}

async function connect() {
  try {
    S.pin = localStorage.getItem("mq.pin:" + S.user) || "";
    let st = (await call("GET", "/api/ping")).pin, msg = "";
    for (let i = 0; st !== "ok" && i < 5; i++) {
      const pin = await askPin(st === "none" ? "new" : "enter", msg);
      if (pin === null) {
        if (st === "bad") { localStorage.removeItem(LS.pw); sessionStorage.removeItem(LS.pw); location.reload(); await new Promise(() => {}); }
        throw new Error("PIN が未設定です");
      }
      S.pin = await pinToken(pin, S.user);
      if (st === "none") await call("POST", "/api/pin", { pin: S.pin });
      st = (await call("GET", "/api/ping")).pin;
      msg = st === "ok" ? "" : "PIN が違います。";
    }
    if (st !== "ok") throw new Error("PIN が確認できません");
    localStorage.setItem("mq.pin:" + S.user, S.pin);
    S.online = true;
    await Promise.all([pullProgress(), pullOverrides(), pullSups(), pullQa(), pullPins()]);
    await pushProgress(true);
  } catch (e) {
    S.online = false;
    toast("同期サーバーに接続できません（この端末だけで記録します）: " + e.message);
  }
}

function renderLock() {
  setTitle("医学クイズ");
  app().innerHTML = `<form class="card lock" id="f">
    <h2 style="margin-top:0">ログイン</h2>
    <label class="field">ユーザー名（進捗はユーザーごと。別の端末でも同じ名前で）</label>
    <input id="user" autocomplete="username" value="${esc(localStorage.getItem(LS.user) || "")}" maxlength="32" required>
    <label class="field">パスワード</label>
    <input type="password" id="pw" autocomplete="current-password" required>
    <label class="small"><input type="checkbox" id="rem" checked> この端末で記憶する</label>
    <div class="row end" style="margin-top:10px"><button class="primary">開く</button></div>
    <p class="small muted" id="msg"></p></form>`;
  (localStorage.getItem(LS.user) ? $("#pw") : $("#user")).focus();
  $("#f").onsubmit = async (e) => {
    e.preventDefault();
    $("#msg").textContent = "確認中…";
    if (!(await unlock($("#pw").value, $("#user").value, $("#rem").checked))) $("#msg").textContent = "パスワードが違います。";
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
function rec(q) {
  const r = S.progress[q.id];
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
  Object.assign(q, o.data);
  const isTf = (q.options || []).length === 2 && q.options.every((x) => ["○", "×"].includes(x.id));
  q.flags = [...new Set([...(q.flags || []).filter((f) => f !== "修正済" && (isTf || f !== "○×")), "修正済"])];
}
function revertLocal(qid) { if (S.orig[qid]) Object.assign(S.byId[qid], JSON.parse(JSON.stringify(S.orig[qid]))); }
async function pullPins() { S.pins = {}; for (const x of (await call("GET", "/api/slidepins")).pins || []) S.pins[x.qid] = x; }
async function pullQa() { S.qa = (await call("GET", "/api/qa")).qa || []; }
async function pullSups() { S.sups = (await call("GET", "/api/supplements")).supplements || []; }
const supsFor = (q) => S.sups.filter((s) => s.qid === q.id);

// ---------------------------------------------------------------- selection
function pool(subject) {
  const qs = subject ? S.subjects[subject].questions : Object.values(S.byId);
  const st = S.settings, key = subject || "*";
  const kinds = st.kinds[key], units = st.units[key];
  return qs.filter((q) => (!kinds || !kinds.length || kinds.includes(q.kind)) &&
    (!units || !units.length || !subject || units.includes(q.unit)));
}
function pick(qs, n, mode) {
  if (mode === "review") {
    return qs.filter((q) => ["ng", "due"].includes(status(q)))
      .sort((a, b) => (rec(a).box - rec(b).box) || (rec(a).due - rec(b).due)).slice(0, n);
  }
  const out = shuffle(qs.filter((q) => ["ng", "due"].includes(status(q)))).slice(0, Math.ceil(n * 0.4));
  const byUnit = {};
  for (const q of qs) if (status(q) === "new") (byUnit[q.subject + "/" + q.unit] ||= []).push(q);
  const cover = (k) => { const s = summarize(qs.filter((q) => q.subject + "/" + q.unit === k)); return s.done / s.total; };
  const keys = Object.keys(byUnit).sort((a, b) => cover(a) - cover(b) || Math.random() - 0.5);
  for (const k of keys) shuffle(byUnit[k]);
  while (out.length < n && keys.some((k) => byUnit[k].length)) {
    for (const k of keys) { if (out.length >= n) break; const q = byUnit[k].shift(); if (q) out.push(q); }
  }
  if (out.length < n) {
    const rest = qs.filter((q) => !out.includes(q)).sort((a, b) => (rec(a)?.box ?? 0) - (rec(b)?.box ?? 0));
    out.push(...rest.slice(0, n - out.length));
  }
  return shuffle(out);
}

// ---------------------------------------------------------------- views
function setTitle(t) { $("#title").textContent = t; document.title = t + " | 医学クイズ"; }

function renderHome() {
  S.view = "home"; setTitle("医学クイズ");
  const sAll = summarize(Object.values(S.byId));
  let html = `<div class="card"><div class="row"><div class="grow"><b>${esc(S.user)}</b> さん ${S.api ? (S.online ? '<span class="tag">同期中</span>' : '<span class="tag warn">オフライン</span>') : ""}
    ${statsLine(sAll)}</div></div>${bar(sAll)}
    <div class="row" style="margin-top:12px">
      <button class="primary" data-go="quiz" data-s="">全科目から ${S.settings.n} 問</button>
      <button data-go="review" data-s="" ${sAll.due ? "" : "disabled"}>復習（${sAll.due}）</button>
      ${S.online ? `<button id="everyone">みんなの進捗</button>` : ""}</div></div>`;
  for (const s of S.index.subjects) {
    const sum = summarize(S.subjects[s.name].questions);
    html += `<button class="card subject" data-subj="${esc(s.name)}"><h3>${esc(s.name)}</h3>${bar(sum)}${statsLine(sum)}</button>`;
  }
  html += `<p class="small muted center">データ更新: ${esc(S.index.built)}</p>`;
  app().innerHTML = html;
  app().querySelectorAll("[data-subj]").forEach((b) => (b.onclick = () => renderSubject(b.dataset.subj)));
  $("#everyone") && ($("#everyone").onclick = renderEveryone);
  bindGo();
}

function bindGo() {
  app().querySelectorAll("[data-go]").forEach((b) => (b.onclick = () => {
    const subj = b.dataset.s || null, go = b.dataset.go, qs = pool(subj);
    if (go === "quiz") startQuiz(pick(qs, S.settings.n, "normal"), subj);
    if (go === "review") startQuiz(pick(qs, S.settings.n, "review"), subj);
    if (go === "cards") startCards(pick(qs, Math.max(S.settings.n, 10), "normal"), subj);
    if (go === "cards-review") startCards(pick(qs, 30, "review"), subj);
    if (go === "ask") renderAskPage(subj);
  }));
}

function renderSubject(name) {
  S.view = "subject"; setTitle(name);
  const b = S.subjects[name], key = name;
  const kinds = [...new Set(b.questions.map((q) => q.kind))];
  const selK = S.settings.kinds[key] || [], selU = S.settings.units[key] || [];
  const sp = summarize(pool(name));
  const unitRows = b.units.map((u) => {
    const s = summarize(b.questions.filter((q) => q.unit === u.id));
    return `<tr><td>${esc(u.id)}</td><td>${esc(u.title)}</td><td class="num">${s.done}/${s.total}</td>
      <td class="num">${s.done ? Math.round((100 * (s.done - s.ng)) / s.done) : "-"}%</td><td class="num">${s.ng || ""}</td></tr>`;
  }).join("");
  const subjSups = S.sups.filter((x) => x.subject === name && !x.qid);
  app().innerHTML = `
  <div class="card">
    <label class="field">種別（未選択＝すべて）</label>
    <div class="chips">${kinds.map((k) => `<button class="chip ${selK.includes(k) ? "on" : ""}" data-k="${k}">${KIND[k] || k}（${b.questions.filter((q) => q.kind === k).length}）</button>`).join("")}</div>
    <label class="field">単元（未選択＝すべて）</label>
    <div class="chips">${b.units.map((u) => `<button class="chip ${selU.includes(u.id) ? "on" : ""}" data-u="${esc(u.id)}" title="${esc(u.title)}">${esc(u.id)}</button>`).join("")}</div>
    <label class="field">1回の問題数</label>
    <select id="n">${[3, 5, 10, 20].map((x) => `<option ${x === S.settings.n ? "selected" : ""}>${x}</option>`).join("")}</select>
    <div style="margin-top:14px">${bar(sp)}${statsLine(sp)}</div>
    <div class="row" style="margin-top:12px">
      <button class="primary" data-go="quiz" data-s="${esc(name)}">演習スタート</button>
      <button data-go="review" data-s="${esc(name)}" ${sp.due ? "" : "disabled"}>復習（${sp.due}）</button>
      <button data-go="cards" data-s="${esc(name)}">フラッシュカード</button>
      <button data-go="cards-review" data-s="${esc(name)}" ${sp.due ? "" : "disabled"}>復習カード</button>
      ${S.online ? `<button data-go="ask" data-s="${esc(name)}">AIに質問</button>` : ""}
    </div>
  </div>
  <div class="card"><b>単元ごとの進捗</b>
    <table><tr><th>単元</th><th>タイトル</th><th class="num">解答済</th><th class="num">正答率</th><th class="num">要復習</th></tr>${unitRows}</table></div>
  ${S.online && (b.slides || []).length ? `<div class="card"><b>講義スライド</b> <span class="small muted">（画面の下に開きます）</span>
    <div class="slist">${[...b.slides].sort((x, y) => unitKey(x.lec) - unitKey(y.lec) || x.name.localeCompare(y.name)).map((f) =>
      `<button class="ghost small" data-slf="${f.id}"><span class="tag">${esc(f.lec || "？")}</span> ${esc(f.name)} <span class="muted">${f.pages}p</span></button>`).join("")}</div></div>` : ""}
  ${S.online ? `<div class="card" id="qalog"></div>` : ""}
  ${subjSups.length ? `<div class="card"><b>AI補足（科目全体）</b>${subjSups.map(supHtml).join("")}</div>` : ""}`;
  const toggle = (obj, val) => { const a = obj[key] || (obj[key] = []); const i = a.indexOf(val); i < 0 ? a.push(val) : a.splice(i, 1); save(LS.set, S.settings); renderSubject(name); };
  app().querySelectorAll("[data-k]").forEach((x) => (x.onclick = () => toggle(S.settings.kinds, x.dataset.k)));
  app().querySelectorAll("[data-u]").forEach((x) => (x.onclick = () => toggle(S.settings.units, x.dataset.u)));
  $("#n").onchange = (e) => { S.settings.n = +e.target.value; save(LS.set, S.settings); };
  bindSupDelete(() => renderSubject(name));
  if (S.online) { drawQaLog(name, ""); pullQa().then(() => { if (S.view === "subject" && $("#qalog")) drawQaLog(name, $("#qaf")?.value || ""); }).catch(() => {}); }
  app().querySelectorAll("[data-slf]").forEach((x) => (x.onclick = () => openSlides(name, null, false, x.dataset.slf)));
  bindGo();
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
    ${list.map((x) => `<details class="qa${x.archived ? " arch" : ""}"><summary><span class="muted small">${d(x.at)}${x.label ? " ・" + esc(x.label) : ""}</span>
      ${x.mine ? (tab === "all" ? `<span class="tag">自分</span>` : x.shared ? `<span class="tag">共有中</span>` : `<span class="tag gray">非共有</span>`) : ""}${x.archived ? `<span class="tag gray">アーカイブ</span>` : ""}
      ${esc(x.question.length > 70 ? x.question.slice(0, 70) + "…" : x.question)}</summary>
      <div class="small muted" style="margin-top:6px">質問: ${esc(x.question)}</div><div class="pre" style="margin-top:6px">${md(x.answer)}</div>
      ${x.mine ? `<div class="row end" style="gap:6px">
        <button class="ghost small" data-qaset="${x.id}" data-f="shared" data-v="${!x.shared}">${x.shared ? "共有解除" : "共有する"}</button>
        <button class="ghost small" data-qaset="${x.id}" data-f="archived" data-v="${!x.archived}">${x.archived ? "アーカイブから戻す" : "アーカイブ（非表示）"}</button>
        <button class="ghost small" data-qadel="${x.id}">削除</button></div>` : ""}</details>`).join("")}`;
  const redraw = () => drawQaLog(name, $("#qaf", box)?.value ?? filter);
  box.querySelectorAll("[data-qatab]").forEach((b) => (b.onclick = () => { S.qaTab = b.dataset.qatab; drawQaLog(name, ""); }));
  const ca = $("#qaarch", box); if (ca) ca.onchange = () => { S.qaArch = ca.checked; redraw(); };
  const qaf = $("#qaf", box);
  if (qaf) qaf.oninput = () => { const pos = qaf.selectionStart; drawQaLog(name, qaf.value); const n = $("#qaf"); n.focus(); n.setSelectionRange(pos, pos); };
  box.querySelectorAll("[data-qaset]").forEach((b) => (b.onclick = async () => {
    const id = +b.dataset.qaset, fld = b.dataset.f, v = b.dataset.v === "true";
    try {
      await call("PUT", "/api/qa", { id, [fld]: v });
      const x = S.qa.find((y) => y.id === id); if (x) x[fld] = v;
      toast(fld === "shared" ? (v ? "みんなに共有しました（匿名）" : "共有を解除しました") : (v ? "アーカイブしました" : "アーカイブから戻しました"));
      redraw();
    } catch (e) { toast("変更できません: " + e.message); }
  }));
  box.querySelectorAll("[data-qadel]").forEach((b) => (b.onclick = async () => {
    if (!confirm("この質問を削除しますか？（共有分からも消えます）")) return;
    try { await call("DELETE", "/api/qa?id=" + b.dataset.qadel); S.qa = S.qa.filter((x) => String(x.id) !== b.dataset.qadel); redraw(); }
    catch (e) { toast("削除できません: " + e.message); }
  }));
}

function renderEveryone() {
  S.view = "everyone"; setTitle("みんなの進捗");
  const users = Object.keys(S.all).sort((a, b) => (a === S.user ? -1 : b === S.user ? 1 : a.localeCompare(b)));
  for (const n of S.names) if (!users.includes(n)) users.push(n);
  if (!users.includes(S.user)) users.unshift(S.user);
  const subs = S.index.subjects.map((s) => s.name);
  const cell = (u, qs) => {
    const p = u === S.user ? S.progress : S.all[u] || {};
    const s = summarize(qs, (q) => (u === S.user ? rec(q) : p[q.id] || (seedFor(u) && q.seed ? { res: q.seed, due: q.seed === "ok" ? Infinity : 0 } : null)));
    const acc = s.done ? Math.round((100 * (s.done - s.ng)) / s.done) : null;
    return `<td class="num">${s.done}/${s.total}<br><span class="small muted">${acc === null ? "" : acc + "%"}</span></td>`;
  };
  const lastOf = (u) => {
    const p = u === S.user ? S.progress : S.all[u] || {};
    const t = Math.max(0, ...Object.values(p).map((r) => r.last || 0));
    return t ? new Date(t).toLocaleDateString("ja-JP", { month: "numeric", day: "numeric" }) : "-";
  };
  app().innerHTML = `<div class="card"><p class="small muted">解答済／問題数（下段は正答率）。</p><div style="overflow-x:auto">
    <table><tr><th>ユーザー</th><th class="num">全体</th>${subs.map((s) => `<th class="num">${esc(s)}</th>`).join("")}<th class="num">最終</th></tr>
    ${users.map((u) => `<tr><td>${u === S.user ? "<b>" + esc(u) + "</b>" : esc(u)}</td>${cell(u, Object.values(S.byId))}
      ${subs.map((s) => cell(u, S.subjects[s].questions)).join("")}<td class="num small">${lastOf(u)}</td></tr>`).join("")}
    </table></div></div><div class="row"><button id="reload">最新にする</button></div>`;
  $("#reload").onclick = async () => { await pullProgress(); renderEveryone(); };
}

// ---------------------------------------------------------------- quiz
function startQuiz(qs, subject) {
  if (!qs.length) { toast("該当する問題がありません"); return; }
  S.session = { qs, i: 0, results: [], subject, picked: new Set(), answered: false, hint: false };
  renderQuestion();
}
function tags(q) {
  const t = [`<span class="tag">${KIND[q.kind] || q.kind}</span>`];
  if (q.unit) t.push(`<span class="tag gray">${esc(q.unit)}</span>`);
  t.push(`<span class="tag gray">${esc(q.kind === "original" ? q.label : q.source)}</span>`);
  for (const f of q.flags || []) t.push(`<span class="tag warn">${esc(f === "画像" ? "画像あり（未掲載）" : f)}</span>`);
  return t.join("");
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
    const ex = s.answered && o.expl ? `<span class="expl pre">${esc(o.expl)}</span>` : "";
    const tf = (q.flags || []).includes("○×");
    return `<button class="${cls}${tf ? " tf" : ""}" data-o="${esc(o.id)}" ${s.answered ? "disabled" : ""}>
      <span class="lab">${esc(o.id)}</span><span class="optbody"><span class="pre">${esc(tf ? "" : o.text)}</span>${ex}</span><span class="mark">${mark}</span></button>`;
  }).join("");
  let after = "";
  if (s.answered && q.kind !== "written") {
    const r = s.results[s.i];
    after = `<div class="verdict ${r.ok ? "ok" : "ng"}">${r.ok ? "正解" : "不正解"}　<span class="small muted">正解: ${esc(q.answer.join(", "))}</span></div>`;
  }
  const sups = s.answered ? supsFor(q) : [];
  const explain = s.answered && (q.explanation || q.note || sups.length)
    ? `<div class="explain"><div class="pre">${esc(q.explanation)}</div>${q.note ? `<div class="note pre">${esc(q.note)}</div>` : ""}
       ${sups.length ? `<div class="sups"><b class="small">AI補足</b>${sups.map(supHtml).join("")}</div>` : ""}</div>` : "";
  let buttons;
  if (q.kind === "written") {
    buttons = s.answered ? `<button data-self="0">できなかった</button><button class="primary" data-self="1">できた</button>`
      : `<button class="primary" id="reveal">答えを見る</button>`;
  } else {
    buttons = s.answered ? `<button class="primary" id="next">${s.i + 1 < s.qs.length ? "次へ" : "結果を見る"} <kbd>Enter</kbd></button>`
      : `<button class="primary" id="submit" ${s.picked.size ? "" : "disabled"}>回答する <kbd>Enter</kbd></button>`;
  }
  app().innerHTML = `
    <div class="row" style="margin-bottom:10px">${dots()}<span class="grow"></span>
      <button class="ghost small" id="report">形式の不備を報告</button></div>
    <div class="card">
      <div class="qhead">${tags(q)}</div>
      <div class="stem pre">${esc(q.stem)}</div>
      ${multi && !s.answered ? `<p class="small muted">${q.answer.length}つ選んでください</p>` : ""}
      <div class="opts">${optHtml}</div>
      ${s.hint || s.answered ? (q.hint ? `<div class="hint pre">💡 ${esc(q.hint)}</div>` : "") : ""}
      ${after}${explain}
    </div>
    <div class="actions row end">
      ${!s.answered && q.hint ? `<button id="hintb" ${s.hint ? "disabled" : ""}>ヒント <kbd>H</kbd></button>` : ""}
      ${s.answered && S.online ? `<button id="askb">AIに質問</button>` : ""}
      ${s.answered && hasSlides(q) ? `<button id="slb">関連スライドを開く</button>` : ""}
      <span class="grow"></span>${buttons}
    </div>
    <div id="askbox"></div>`;
  app().querySelectorAll("[data-o]").forEach((b) => (b.onclick = () => choose(b.dataset.o)));
  $("#hintb") && ($("#hintb").onclick = () => { s.hint = true; renderQuestion(); });
  $("#submit") && ($("#submit").onclick = submit);
  $("#next") && ($("#next").onclick = next);
  $("#reveal") && ($("#reveal").onclick = () => { s.answered = true; renderQuestion(); });
  $("#report").onclick = () => openReport(q, renderQuestion);
  $("#askb") && ($("#askb").onclick = () => mountChat($("#askbox"), q.subject, q));
  $("#slb") && ($("#slb").onclick = () => openSlides(q.subject, q));
  if (SV.open) { if (s.answered && hasSlides(q)) openSlides(q.subject, q, true); else if (!s.answered) slidesNeutral(q.subject); }
  app().querySelectorAll("[data-self]").forEach((b) => (b.onclick = () => {
    const ok = b.dataset.self === "1";
    s.results[s.i] = { q, ok, picked: ok ? "自己採点○" : "自己採点×" }; record(q, ok); next();
  }));
  bindSupDelete(renderQuestion);
  if (S.chats[q.id]?.length) mountChat($("#askbox"), q.subject, q);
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
function next() {
  const s = S.session;
  s.i++; s.picked = new Set(); s.answered = false; s.hint = false;
  if (s.i >= s.qs.length) renderResult(); else renderQuestion();
}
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
function openReport(q, rerender) {
  if (!S.online) {
    toast("同期サーバーに接続していないため、報告できません");
    return;
  }
  const fixed = (q.flags || []).includes("修正済");
  const d = dialog(`<h3>形式の不備を報告</h3>
    <p class="small muted">${esc(q.label)}</p>
    <label class="field">どこがおかしいか（任意。書くとAIが直しやすくなります）</label>
    <textarea id="cm" rows="3" placeholder="例：最後の選択肢に次の問題文が混ざっている／正解がずれている"></textarea>
    <div class="row" style="margin-top:10px">
      <button class="primary" id="ai">AIでその場で直す</button>
      <button id="only">報告だけ（次回の publish で直す）</button>
      <button id="manual">手で直す</button>
      ${fixed ? `<button id="revert">修正前に戻す</button>` : ""}
      <span class="grow"></span><button id="close">閉じる</button></div>
    <p class="small" id="st"></p>`);
  const st = $("#st", d);
  const send = async (ai) => {
    st.textContent = ai ? "AIが直しています…（10〜30秒）" : "送信中…";
    d.querySelectorAll("button").forEach((b) => (b.disabled = true));
    try {
      const r = await call("POST", "/api/report", { qid: q.id, subject: q.subject, raw_hash: q.rh, raw: q.raw, comment: $("#cm", d).value, question: q, ai });
      if (ai && r.fixed) { applyOverride({ qid: q.id, data: r.fixed, raw_hash: q.rh }); toast("直しました（全員に反映されます）"); d.close(); rerender(); return; }
      st.textContent = ai ? `AIでは直せませんでした（${r.reason || ""}）。報告は記録したので、次回の publish で確認します。「手で直す」も使えます。` : "報告しました。次回の publish で確認します。";
    } catch (e) { st.textContent = "失敗: " + e.message; }
    d.querySelectorAll("button").forEach((b) => (b.disabled = false));
  };
  $("#ai", d).onclick = () => send(true);
  $("#only", d).onclick = () => send(false);
  $("#manual", d).onclick = () => { d.close(); openManual(q, rerender); };
  $("#close", d).onclick = () => d.close();
  $("#revert", d) && ($("#revert", d).onclick = async () => {
    await call("DELETE", "/api/override?qid=" + encodeURIComponent(q.id)); revertLocal(q.id); d.close(); rerender(); toast("元に戻しました");
  });
}
function openManual(q, rerender) {
  const d = dialog(`<h3>手で直す</h3>
    <label class="field">問題文</label><textarea id="stem" rows="5">${esc(q.stem)}</textarea>
    <label class="field">選択肢（1行に1つ。「a. 本文」の形。記述問題なら空）</label>
    <textarea id="opts" rows="7">${esc(q.options.map((o) => `${o.id}. ${o.text}`).join("\n"))}</textarea>
    <label class="field">正解（記号をカンマ区切り。例: a, c）</label><input id="ans" value="${esc(q.answer.join(", "))}">
    <label class="field">解説</label><textarea id="ex" rows="5">${esc(q.explanation)}</textarea>
    <div class="row" style="margin-top:10px"><button class="primary" id="save">保存（全員に反映）</button><span class="grow"></span><button id="close">閉じる</button></div>
    <p class="small" id="st"></p>`);
  $("#close", d).onclick = () => d.close();
  $("#save", d).onclick = async () => {
    const prev = Object.fromEntries(q.options.map((o) => [o.id, o.expl]));
    const options = $("#opts", d).value.split("\n").map((l) => l.trim()).filter(Boolean).map((l) => {
      const m = l.match(/^(\S+?)[.．:：)）]\s*(.*)$/) || l.match(/^(\S+)\s+(.*)$/) || [null, l, ""];
      return { id: m[1], text: m[2], expl: prev[m[1]] || "" };
    });
    const data = {
      kind: options.length ? (q.kind === "written" ? "past" : q.kind) : "written",
      stem: $("#stem", d).value.trim(), options, explanation: $("#ex", d).value,
      answer: options.length ? $("#ans", d).value.split(/[,、\s]+/).filter(Boolean) : [], hint: q.hint,
    };
    try {
      await call("POST", "/api/override", { qid: q.id, data, raw_hash: q.rh });
      applyOverride({ qid: q.id, data, raw_hash: q.rh }); d.close(); rerender(); toast("保存しました");
    } catch (e) { $("#st", d).textContent = "保存できません: " + e.message; }
  };
}

// ---------------------------------------------------------------- AIに質問
function renderAskPage(subject) {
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
      <div class="row"><textarea id="askq" class="grow" rows="2" placeholder="${q ? "この問題について質問（例：選択肢cがなぜ誤りか）" : "質問を入力"}"></textarea>
      <button class="primary" id="send">送信</button></div></div>`;
    $("#send", box).onclick = send;
    $("#askq", box).onkeydown = (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) send(); };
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
        .then((r) => S.qa.unshift({ id: r.id, subject, qid: q ? q.id : null, label: q ? q.label : "", unit: q ? q.unit : "", question: text, answer: ans.content, at: now(), mine: true, shared: true, archived: false }))
        .catch(() => {});
    }
    box.scrollIntoView({ block: "end" });
  };
  const saveSup = async (i) => {
    const m = hist[i]; if (m.saved) return;
    const question = hist[i - 1]?.content || "";
    try {
      await call("POST", "/api/supplement", { subject, qid: q ? q.id : null, unit: q ? q.unit : "", title: question, body: m.content });
      m.saved = true; await pullSups(); draw(); toast("補足に保存しました");
    } catch (e) { toast("保存できません: " + e.message); }
  };
  draw();
  $("#askq", box).focus();
}


// ---------------------------------------------------------------- slides viewer（画面下部）
const PDFJS = "https://cdn.jsdelivr.net/npm/pdfjs-dist@4.10.38/build/";
const SV = { layout: localStorage.getItem("mq.sp.layout") || (matchMedia("(min-width: 900px)").matches ? "side" : "bottom"), open: false, subject: "", q: null, files: [], fid: "", page: 1, cands: [], docs: new Map(), fit: matchMedia("(max-width: 600px)").matches ? "width" : "page", busy: 0 };
const unitKey = (u) => { const m = String(u || "").match(/\d+/); return m ? +m[0] : 999; };
function slideFiles(subject) { return S.subjects[subject]?.slides || []; }
function slideCands(subject, q) {
  const files = slideFiles(subject), out = [];
  const add = (fid, page, why) => { if (files.some((f) => f.id === fid) && !out.some((c) => c.fid === fid && c.page === page)) out.push({ fid, page, why }); };
  if (!q) return out;
  const pin = S.pins[q.id]; if (pin) add(pin.file, pin.page, "📌");
  for (const [fi, p] of q.sl || []) { const f = S.subjects[subject].slides[fi]; if (f) add(f.id, p, ""); }
  if (!out.length) { const f = files.find((x) => x.lec && x.lec === q.unit); if (f) add(f.id, 1, ""); }
  return out;
}
function hasSlides(q) { return S.online && slideCands(q.subject, q).length > 0; }
let pdfjs = null;
async function loadPdfjs() {
  if (!pdfjs) { pdfjs = await import(PDFJS + "pdf.min.mjs"); pdfjs.GlobalWorkerOptions.workerSrc = PDFJS + "pdf.worker.min.mjs"; }
  return pdfjs;
}
async function getDoc(fid) {
  let d = SV.docs.get(fid);
  if (!d) {
    d = (async () => {
      const r = await call("GET", "/api/slide/" + fid, null, true);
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
      <select id="sp-file"></select>
      <span class="sp-nav"><button class="ghost" id="sp-prev" title="前のページ（←）">‹</button>
      <input id="sp-page" inputmode="numeric"><span class="muted" id="sp-total"></span>
      <button class="ghost" id="sp-next" title="次のページ（→）">›</button></span>
      <span id="sp-cands" class="sp-cands"></span><span class="grow"></span>
      <button class="ghost small sp-morebtn" id="sp-more" title="その他の操作">⋯</button>
      <span class="sp-extra">
      <button class="ghost small" id="sp-pin" title="いま表示しているページを、この問題の関連ページとして登録（全員に反映）">📌 このページを関連付け</button>
      <button class="ghost small" id="sp-layout" title="スライドの表示位置を切り替え"></button>
      <button class="ghost small" id="sp-fit" title="ページ全体／幅に合わせる"></button>
      <button class="ghost small" id="sp-tab" title="別タブで開く">別タブ ↗</button>
      </span>
      <button class="ghost" id="sp-close" title="閉じる">×</button>
    </div>
    <div class="sp-view" id="sp-view" tabindex="0"><div id="sp-pages"></div><p class="muted center" id="sp-msg"></p></div>`;
  document.body.appendChild(el);
  $("#sp-close").onclick = closeSlides;
  $("#sp-more").onclick = () => el.classList.toggle("more");
  $(".sp-extra", el).addEventListener("click", () => el.classList.remove("more"));
  $("#sp-layout").onclick = () => { SV.layout = SV.layout === "side" ? "bottom" : "side"; localStorage.setItem("mq.sp.layout", SV.layout); applyLayout(); drawPage(); };
  $("#sp-prev").onclick = () => goPage(SV.page - 1);
  $("#sp-next").onclick = () => goPage(SV.page + 1);
  $("#sp-page").onchange = (e) => goPage(parseInt(e.target.value, 10) || 1);
  $("#sp-file").onchange = (e) => showSlide(e.target.value, 1);
  $("#sp-fit").onclick = () => { SV.fit = SV.fit === "page" ? "width" : "page"; drawPage(); };
  $("#sp-tab").onclick = openSlideTab;
  $("#sp-pin").onclick = pinSlide;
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
      localStorage.setItem(SV.layout === "side" ? "mq.sp.w" : "mq.sp.h", SV.layout === "side" ? el.offsetWidth : el.offsetHeight);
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
  if (side) { el.style.height = ""; el.style.setProperty("--spw", (Math.min(Number(localStorage.getItem("mq.sp.w")) || Math.round(window.innerWidth * 0.46), window.innerWidth - 260)) + "px"); }
  else { el.style.removeProperty("--spw"); el.style.height = (Number(localStorage.getItem("mq.sp.h")) || Math.round(window.innerHeight * (window.innerWidth <= 600 ? 0.5 : 0.45))) + "px"; }
  $("#sp-layout").textContent = side ? "▭ 下に表示" : "◫ 右に並べる";
  padBody();
}
function padBody() {
  const el = $("#slidepanel"), side = SV.layout === "side";
  document.body.style.paddingBottom = SV.open && !side ? el.offsetHeight + 16 + "px" : "";
  document.body.style.paddingRight = SV.open && side ? el.offsetWidth + "px" : "";
}
function openSlides(subject, q, keepPage = false, fid = null) {
  const el = panel();
  const sameQ = SV.open && SV.q && q && SV.q.id === q.id;
  SV.subject = subject; SV.q = q; SV.files = slideFiles(subject); SV.cands = slideCands(subject, q);
  if (!SV.files.length) { toast("この科目の講義スライドはありません"); return; }
  SV.open = true; el.hidden = false; applyLayout();
  $("#sp-file").innerHTML = SV.files.map((f) => `<option value="${f.id}">${esc((f.lec ? f.lec + " " : "") + f.name)}</option>`).join("");
  $("#sp-pin").hidden = !q;
  $("#sp-cands").innerHTML = SV.cands.length ? `<span class="small muted">関連:</span>` + SV.cands.map((c, i) => {
    const f = SV.files.find((x) => x.id === c.fid);
    return `<button class="chip small" data-cand="${i}" title="${esc(f.name)}">${c.why}${esc(f.lec || "")} p.${c.page}</button>`;
  }).join("") : "";
  $("#sp-cands").querySelectorAll("[data-cand]").forEach((b) => (b.onclick = () => { const c = SV.cands[+b.dataset.cand]; showSlide(c.fid, c.page); }));
  if (SV.fid && SV.files.some((f) => f.id === SV.fid)) $("#sp-file").value = SV.fid;
  if (fid) return showSlide(fid, 1);
  if (keepPage && sameQ) return drawPage();
  const c = SV.cands[0];
  return c ? showSlide(c.fid, c.page) : showSlide(SV.fid && SV.files.some((f) => f.id === SV.fid) ? SV.fid : SV.files[0].id, keepPage ? SV.page : 1);
}
function slidesNeutral(subject) { // 未回答の問題に移ったとき：前の問題の候補を消す（答えのネタばれ防止）
  if (!SV.open) return;
  if (SV.subject !== subject) { openSlides(subject, null); return; }
  SV.q = null; SV.cands = [];
  $("#sp-cands").innerHTML = `<span class="small muted">回答すると関連ページが出ます</span>`; $("#sp-pin").hidden = true;
}
function closeSlides() { SV.open = false; $("#slidepanel").hidden = true; document.body.classList.remove("sp-side"); padBody(); }
async function showSlide(fid, page) {
  const same = SV.fid === fid && SV.els?.length && SV.els[0].isConnected;
  SV.fid = fid; SV.page = page; $("#sp-file").value = fid;
  if (same) { $("#sp-fit").textContent = SV.fit === "page" ? "幅に合わせる" : "全体を表示"; goPage(page); } else await drawPage();
}
function goPage(n) {
  const f = SV.files.find((x) => x.id === SV.fid); if (!f) return;
  SV.page = Math.max(1, Math.min(f.pages, n)); syncPageUi();
  const el = SV.els?.[SV.page - 1]; if (el) $("#sp-view").scrollTop = el.offsetTop - 6;
}
function syncPageUi() {
  const f = SV.files.find((x) => x.id === SV.fid); if (!f) return;
  const inp = $("#sp-page"); if (document.activeElement !== inp) inp.value = SV.page;
  $("#sp-total").textContent = " / " + f.pages;
  $("#sp-cands").querySelectorAll("[data-cand]").forEach((b) => { const c = SV.cands[+b.dataset.cand]; b.classList.toggle("on", c.fid === SV.fid && c.page === SV.page); });
}
function trackPage() { // スクロール位置から「いま見ているページ」を求める
  if (!SV.els?.length) return;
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
  $("#sp-fit").textContent = SV.fit === "page" ? "幅に合わせる" : "全体を表示";
  syncPageUi();
  const msg = $("#sp-msg"), box = $("#sp-pages"), view = $("#sp-view");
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
async function renderPg(d, doc, dpr, ticket) {
  if (d._ok || d._busy) return; d._busy = true;
  try {
    const page = await doc.getPage(+d.dataset.i), vp = page.getViewport({ scale: d._scale * dpr });
    const cv = document.createElement("canvas"); cv.width = vp.width; cv.height = vp.height;
    cv.style.width = "100%"; cv.style.height = "100%";
    await page.render({ canvasContext: cv.getContext("2d"), viewport: vp }).promise;
    if (ticket === SV.busy && d.isConnected) { d.replaceChildren(cv); d._ok = true; }
  } catch (e) {} finally { d._busy = false; }
}
function releasePg(d) { if (d._ok) { d.replaceChildren(); d._ok = false; } } // 遠くのページはメモリ節約のため破棄
async function openSlideTab() {
  const w = window.open("", "_blank"); // ポップアップブロック回避のため先に開く
  try {
    const { bytes } = await getDoc(SV.fid);
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    if (w) w.location.href = url + "#page=" + SV.page; else location.href = url + "#page=" + SV.page;
  } catch (e) { if (w) w.close(); toast("開けません: " + e.message); }
}
async function pinSlide() {
  const q = SV.q; if (!q) return;
  try {
    await call("POST", "/api/slidepin", { qid: q.id, file: SV.fid, page: SV.page });
    S.pins[q.id] = { qid: q.id, file: SV.fid, page: SV.page, by: S.user };
    toast(`この問題の関連ページを p.${SV.page} にしました`);
    openSlides(SV.subject, q, true);
  } catch (e) { toast("登録できません: " + e.message); }
}

// ---------------------------------------------------------------- flashcards
function startCards(qs, subject) {
  if (!qs.length) { toast("該当する問題がありません"); return; }
  S.session = { cards: qs, i: 0, flipped: false, subject, known: 0, results: [] };
  renderCard();
}
function renderCard() {
  const s = S.session, q = s.cards[s.i];
  S.view = "cards"; setTitle(`カード ${s.i + 1} / ${s.cards.length}`);
  const ans = q.options.filter((o) => q.answer.includes(o.id));
  const tf = (q.flags || []).includes("○×");
  const front = `<div class="face-label">問題（タップで裏返す）</div><div class="qhead">${tags(q)}</div>
    <div class="stem pre">${esc(q.stem)}</div>
    ${q.options.length && !tf ? `<div class="small pre muted">${q.options.map((o) => `${o.id}. ${esc(o.text)}`).join("\n")}</div>` : ""}`;
  const back = `<div class="face-label">答え</div>
    ${ans.length ? `<div class="answer-big pre">${ans.map((o) => (tf ? esc(o.id) : `${esc(o.id)}. ${esc(o.text)}`)).join("\n")}</div>` : ""}
    ${ans.map((o) => (o.expl ? `<div class="pre small">${esc(o.expl)}</div>` : "")).join("")}
    <div class="explain pre">${esc(q.explanation)}</div>${q.note ? `<div class="note pre">${esc(q.note)}</div>` : ""}`;
  app().innerHTML = `<div class="card flash" id="fc">${s.flipped ? back : front}</div>
   <div class="actions row">
     ${s.flipped && hasSlides(q) ? `<button id="slb">スライド</button>` : ""}
     ${s.flipped ? `<button id="no" class="grow">まだ <kbd>1</kbd></button><button id="yes" class="primary grow">覚えた <kbd>2</kbd></button>`
                 : `<button id="flip" class="primary grow">裏返す <kbd>Space</kbd></button>`}
   </div>`;
  $("#fc").onclick = () => { s.flipped = !s.flipped; renderCard(); };
  $("#flip") && ($("#flip").onclick = () => { s.flipped = true; renderCard(); });
  const mark = (ok) => {
    record(q, ok); s.results.push({ q, ok, picked: ok ? "カード○" : "カード×" });
    if (ok) s.known++;
    s.i++; s.flipped = false;
    if (s.i >= s.cards.length) renderCardsDone(); else renderCard();
  };
  $("#slb") && ($("#slb").onclick = () => openSlides(q.subject, q));
  if (SV.open) { if (s.flipped && hasSlides(q)) openSlides(q.subject, q, true); else if (!s.flipped) slidesNeutral(q.subject); }
  $("#yes") && ($("#yes").onclick = () => mark(true));
  $("#no") && ($("#no").onclick = () => mark(false));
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
function renderSettings() {
  S.view = "settings"; setTitle("設定");
  const n = Object.keys(S.progress).length;
  app().innerHTML = `<div class="card"><b>${esc(S.user)}</b> でログイン中。
    ${S.api ? (S.online ? "進捗は同期サーバーに保存され、同じユーザー名ならどの端末でも共有されます。" : "同期サーバーに接続できていません（この端末に保存中。接続できたときにまとめて送ります）。") : "同期サーバーは未設定です（進捗はこの端末だけ）。"}
    <div class="row" style="margin-top:8px"><button id="switch">ユーザーを切り替え／ログアウト</button>${S.api ? `<button id="resync">今すぐ同期</button>` : ""}${S.online ? `<button id="chpin">PIN を変更</button>` : ""}</div></div>
    <div class="card"><b>進捗データ</b><p class="small muted">記録 ${n} 問。バックアップや手動の引っ越し用。</p>
    <div class="row"><button id="exp">書き出す（JSON）</button><button id="impb">読み込む</button><input type="file" id="imp" accept=".json" hidden></div></div>
    <div class="card"><b>その他</b><div class="row" style="margin-top:8px"><button id="reset">この端末の進捗を消去</button></div></div>
    <p class="small muted">データ更新: ${esc(S.index.built)}</p>`;
  $("#switch").onclick = () => { localStorage.removeItem(LS.pw); sessionStorage.removeItem(LS.pw); location.reload(); };
  $("#chpin") && ($("#chpin").onclick = async () => {
    const pin = await askPin("change");
    if (pin !== null) { try { const t = await pinToken(pin, S.user); await call("POST", "/api/pin", { pin: t }); S.pin = t; localStorage.setItem("mq.pin:" + S.user, t); toast("PIN を変更しました"); } catch (e) { toast("変更できません: " + e.message); } }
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

// ---------------------------------------------------------------- keys & nav
$("#nav-home").onclick = renderHome;
$("#nav-settings").onclick = renderSettings;
document.addEventListener("keydown", (e) => {
  if (["INPUT", "TEXTAREA"].includes(e.target.tagName) || e.metaKey || e.ctrlKey || document.querySelector("dialog[open]")) return;
  const s = S.session;
  if (S.view === "quiz" && s) {
    const q = s.qs[s.i];
    if (e.key === "Enter") { e.preventDefault(); if (q.kind === "written") { if (!s.answered) { s.answered = true; renderQuestion(); } } else s.answered ? next() : submit(); return; }
    if (e.key.toLowerCase() === "h" && !s.answered && q.hint) { s.hint = true; renderQuestion(); return; }
    const k = e.key.toLowerCase();
    if ((q.flags || []).includes("○×") && (k === "o" || k === "x")) { choose(k === "o" ? "○" : "×"); return; }
    const L = "abcdefghijklmnopqrstuvwxyz";
    const idx = L.indexOf(k) >= 0 ? L.indexOf(k) : "123456789".indexOf(k);
    if (idx >= 0 && q.options[idx]) choose(q.options[idx].id);
  } else if (S.view === "cards" && s) {
    if (e.key === " ") { e.preventDefault(); s.flipped = !s.flipped; renderCard(); }
    if (s.flipped && e.key === "1") $("#no")?.click();
    if (s.flipped && e.key === "2") $("#yes")?.click();
  }
});

boot();
