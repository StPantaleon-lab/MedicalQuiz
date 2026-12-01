// 医学クイズ — 暗号化された問題データをブラウザで復号して出題する。
// 進捗はこのブラウザの localStorage に保存（設定画面から書き出し／読み込み可）。

const KIND = {
  past: "過去問", original: "オリジナル", written: "記述", disease: "見取り図", exam: "検査", lecture: "AI講義",
};
const INTERVAL_DAYS = [0, 1, 2, 4, 8, 16, 32];
const LS = { pw: "mq.pw", prog: "mq.progress.v1", set: "mq.settings.v1" };

const S = {
  meta: null, key: null, index: null, subjects: {}, byId: {},
  progress: load(LS.prog, {}), settings: load(LS.set, { n: 5, kinds: {}, units: {} }),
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
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.hidden = false; clearTimeout(t._h); t._h = setTimeout(() => (t.hidden = true), 2200); }
const app = () => $("#app");

// ---------------------------------------------------------------- crypto
async function deriveKey(pw) {
  const base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pw), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", salt: b64(S.meta.salt), iterations: S.meta.iter, hash: "SHA-256" },
    base, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
}
async function open(blob, key = S.key) {
  const buf = await crypto.subtle.decrypt({ name: "AES-GCM", iv: b64(blob.iv) }, key, b64(blob.ct));
  const stream = new Blob([buf]).stream().pipeThrough(new DecompressionStream("gzip"));
  return JSON.parse(await new Response(stream).text());
}

async function boot() {
  try {
    S.meta = await (await fetch("data/meta.json", { cache: "no-store" })).json();
  } catch {
    app().innerHTML = `<div class="card">問題データ（data/meta.json）が見つかりません。publish.sh でビルドしてください。</div>`;
    return;
  }
  const saved = localStorage.getItem(LS.pw) || sessionStorage.getItem(LS.pw);
  if (saved && (await unlock(saved, false))) return;
  renderLock();
}

async function unlock(pw, remember) {
  try {
    const key = await deriveKey(pw);
    await open(S.meta.check, key);
    S.key = key;
    if (remember) localStorage.setItem(LS.pw, pw); else sessionStorage.setItem(LS.pw, pw);
  } catch { return false; }
  S.index = await open(S.meta.index);
  const v = S.meta.build;
  await Promise.all(S.index.subjects.map(async (s) => {
    const blob = await (await fetch(`data/${s.file}?v=${v}`)).json();
    const b = await open(blob);
    S.subjects[s.name] = b;
    for (const q of b.questions) S.byId[q.id] = q;
  }));
  $("#nav-home").hidden = false; $("#nav-settings").hidden = false;
  renderHome();
  return true;
}

// ---------------------------------------------------------------- progress
function rec(q) {
  const r = S.progress[q.id];
  if (r) return r;
  if (q.seed === "ok") return { n: 1, ok: 1, ng: 0, box: 2, due: Infinity, res: "ok", seeded: true };
  if (q.seed === "ng") return { n: 1, ok: 0, ng: 1, box: 0, due: 0, res: "ng", seeded: true };
  return null;
}
function status(q) {
  const r = rec(q);
  if (!r) return "new";
  if (r.res === "ng") return "ng";
  if (r.due <= now()) return "due";
  return "ok";
}
function record(q, correct) {
  const r = { ...(rec(q) || { n: 0, ok: 0, ng: 0, box: 0 }) };
  delete r.seeded;
  r.n++; r.last = now(); r.res = correct ? "ok" : "ng";
  if (correct) { r.ok++; r.box = Math.min((r.box || 0) + 1, INTERVAL_DAYS.length - 1); }
  else { r.ng++; r.box = 0; }
  r.due = now() + INTERVAL_DAYS[r.box] * 864e5;
  S.progress[q.id] = r;
  save(LS.prog, S.progress);
}
function summarize(qs) {
  let done = 0, ok = 0, ng = 0, due = 0;
  for (const q of qs) {
    const st = status(q);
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
  const out = [];
  const due = shuffle(qs.filter((q) => ["ng", "due"].includes(status(q)))).slice(0, Math.ceil(n * 0.4));
  out.push(...due);
  // 未出題：手薄な単元から順に1問ずつ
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

function renderLock() {
  setTitle("医学クイズ");
  app().innerHTML = `<form class="card lock" id="f">
    <h2 style="margin-top:0">パスワード</h2>
    <input type="password" id="pw" autocomplete="current-password" autofocus>
    <label class="small"><input type="checkbox" id="rem" checked> このブラウザで記憶する</label>
    <div class="row end" style="margin-top:10px"><button class="primary">開く</button></div>
    <p class="small muted" id="msg"></p></form>`;
  $("#f").onsubmit = async (e) => {
    e.preventDefault();
    $("#msg").textContent = "確認中…";
    if (!(await unlock($("#pw").value, $("#rem").checked))) $("#msg").textContent = "パスワードが違います。";
  };
}

function renderHome() {
  S.view = "home"; setTitle("医学クイズ");
  const all = Object.values(S.byId);
  const sAll = summarize(all);
  let html = `<div class="card"><div class="row"><div class="grow"><b>全科目</b>${statsLine(sAll)}</div></div>${bar(sAll)}
    <div class="row" style="margin-top:12px">
      <button class="primary" data-go="quiz" data-s="">全科目から ${S.settings.n} 問</button>
      <button data-go="review" data-s="" ${sAll.due ? "" : "disabled"}>復習（${sAll.due}）</button></div></div>`;
  for (const s of S.index.subjects) {
    const sum = summarize(S.subjects[s.name].questions);
    html += `<button class="card subject" data-subj="${esc(s.name)}"><h3>${esc(s.name)}</h3>${bar(sum)}${statsLine(sum)}</button>`;
  }
  html += `<p class="small muted center">データ更新: ${esc(S.index.built)}</p>`;
  app().innerHTML = html;
  app().querySelectorAll("[data-subj]").forEach((b) => (b.onclick = () => renderSubject(b.dataset.subj)));
  bindGo();
}

function bindGo() {
  app().querySelectorAll("[data-go]").forEach((b) => (b.onclick = () => {
    const subj = b.dataset.s || null, go = b.dataset.go;
    const qs = pool(subj);
    if (go === "quiz") startQuiz(pick(qs, S.settings.n, "normal"), subj);
    if (go === "review") startQuiz(pick(qs, S.settings.n, "review"), subj);
    if (go === "cards") startCards(pick(qs, Math.max(S.settings.n, 10), "normal"), subj);
    if (go === "cards-review") startCards(pick(qs, 30, "review"), subj);
  }));
}

function renderSubject(name) {
  S.view = "subject"; setTitle(name);
  const b = S.subjects[name], key = name;
  const kinds = [...new Set(b.questions.map((q) => q.kind))];
  const selK = S.settings.kinds[key] || [], selU = S.settings.units[key] || [];
  const p = pool(name), sp = summarize(p);
  const unitRows = b.units.map((u) => {
    const s = summarize(b.questions.filter((q) => q.unit === u.id));
    return `<tr><td>${esc(u.id)}</td><td>${esc(u.title)}</td><td class="num">${s.done}/${s.total}</td>
      <td class="num">${s.done ? Math.round((100 * (s.done - s.ng)) / s.done) : "-"}%</td><td class="num">${s.ng || ""}</td></tr>`;
  }).join("");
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
    </div>
  </div>
  <div class="card"><b>単元ごとの進捗</b>
    <table><tr><th>単元</th><th>タイトル</th><th class="num">解答済</th><th class="num">正答率</th><th class="num">要復習</th></tr>${unitRows}</table></div>`;
  const toggle = (obj, val) => { const a = obj[key] || (obj[key] = []); const i = a.indexOf(val); i < 0 ? a.push(val) : a.splice(i, 1); save(LS.set, S.settings); renderSubject(name); };
  app().querySelectorAll("[data-k]").forEach((x) => (x.onclick = () => toggle(S.settings.kinds, x.dataset.k)));
  app().querySelectorAll("[data-u]").forEach((x) => (x.onclick = () => toggle(S.settings.units, x.dataset.u)));
  $("#n").onchange = (e) => { S.settings.n = +e.target.value; save(LS.set, S.settings); };
  bindGo();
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
  if (q.source && q.kind !== "original") t.push(`<span class="tag gray">${esc(q.source)}</span>`);
  if (q.kind === "original") t.push(`<span class="tag gray">${esc(q.label)}</span>`);
  for (const f of q.flags || []) t.push(`<span class="tag warn">${esc(f === "画像" ? "画像あり（未掲載）" : f)}</span>`);
  return t.join("");
}

function dots() {
  const s = S.session;
  return `<div class="progress-dots">${s.qs.map((_, k) => `<i class="${k < s.results.length ? (s.results[k].ok ? "ok" : "ng") : k === s.i ? "cur" : ""}"></i>`).join("")}</div>`;
}

function renderQuestion() {
  const s = S.session, q = s.qs[s.i];
  S.view = "quiz"; setTitle(`${s.i + 1} / ${s.qs.length}`);
  const multi = q.answer.length > 1;
  const optHtml = q.options.map((o, k) => {
    let cls = "opt", mark = "";
    if (s.picked.has(o.id)) cls += " sel";
    if (s.answered) {
      const isAns = q.answer.includes(o.id);
      if (isAns) { cls += " correct"; mark = "正解"; }
      else if (s.picked.has(o.id)) { cls += " wrong"; mark = "×"; }
    }
    const ex = s.answered && o.expl ? `<span class="expl pre">${esc(o.expl)}</span>` : "";
    return `<button class="${cls}" data-o="${esc(o.id)}" ${s.answered ? "disabled" : ""}>
      <span class="lab">${esc(o.id)}</span><span class="optbody"><span class="pre">${esc(o.text)}</span>${ex}</span><span class="mark">${mark}</span></button>`;
  }).join("");

  let after = "";
  if (s.answered && q.kind !== "written") {
    const r = s.results[s.i];
    after = `<div class="verdict ${r.ok ? "ok" : "ng"}">${r.ok ? "正解" : "不正解"}　<span class="small muted">正解: ${esc(q.answer.join(", "))}</span></div>`;
  }
  const explain = s.answered && (q.explanation || q.note)
    ? `<div class="explain"><div class="pre">${esc(q.explanation)}</div>${q.note ? `<div class="note pre">${esc(q.note)}</div>` : ""}</div>` : "";

  let buttons;
  if (q.kind === "written") {
    buttons = s.answered
      ? `<button data-self="0">できなかった</button><button class="primary" data-self="1">できた</button>`
      : `<button class="primary" id="reveal">答えを見る</button>`;
  } else {
    buttons = s.answered
      ? `<button class="primary" id="next">${s.i + 1 < s.qs.length ? "次へ" : "結果を見る"} <kbd>Enter</kbd></button>`
      : `<button class="primary" id="submit" ${s.picked.size ? "" : "disabled"}>回答する <kbd>Enter</kbd></button>`;
  }

  app().innerHTML = `
    <div class="row" style="margin-bottom:10px">${dots()}</div>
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
      <span class="grow"></span>${buttons}
    </div>`;

  app().querySelectorAll("[data-o]").forEach((b) => (b.onclick = () => choose(b.dataset.o)));
  $("#hintb") && ($("#hintb").onclick = () => { s.hint = true; renderQuestion(); });
  $("#submit") && ($("#submit").onclick = submit);
  $("#next") && ($("#next").onclick = next);
  $("#reveal") && ($("#reveal").onclick = () => { s.answered = true; renderQuestion(); });
  app().querySelectorAll("[data-self]").forEach((b) => (b.onclick = () => {
    const ok = b.dataset.self === "1";
    s.results[s.i] = { q, ok, picked: ok ? "自己採点○" : "自己採点×" }; record(q, ok); next();
  }));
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
    const name = q.kind === "original" ? q.label : q.kind === "past" || q.kind === "written" ? `${q.label}「${q.stem.slice(0, 18)}…」` : q.label;
    return `${name} ${r.ok ? "正" : "誤"}（選択: ${r.picked}）`;
  });
  const subj = subject || [...new Set(results.map((r) => r.q.subject))].join("・");
  return `【クイズ結果】${subj} ${d}\n${lines.join("\n")}`;
}

function renderResult() {
  const s = S.session, ok = s.results.filter((r) => r.ok).length;
  S.view = "result"; setTitle("結果");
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
  catch {
    app().insertAdjacentHTML("beforeend", `<textarea style="width:100%;height:160px;margin-top:10px">${esc(text)}</textarea>`);
  }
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
  const front = `<div class="face-label">問題（タップで裏返す）</div><div class="qhead">${tags(q)}</div>
    <div class="stem pre">${esc(q.stem)}</div>
    ${q.options.length ? `<div class="small pre muted">${q.options.map((o) => `${o.id}. ${esc(o.text)}`).join("\n")}</div>` : ""}`;
  const back = `<div class="face-label">答え</div>
    ${ans.length ? `<div class="answer-big pre">${ans.map((o) => `${esc(o.id)}. ${esc(o.text)}`).join("\n")}</div>` : ""}
    ${ans.map((o) => (o.expl ? `<div class="pre small">${esc(o.expl)}</div>` : "")).join("")}
    <div class="explain pre">${esc(q.explanation)}</div>${q.note ? `<div class="note pre">${esc(q.note)}</div>` : ""}`;
  app().innerHTML = `<div class="card flash" id="fc">${s.flipped ? back : front}</div>
   <div class="actions row">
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
  $("#yes") && ($("#yes").onclick = () => mark(true));
  $("#no") && ($("#no").onclick = () => mark(false));
}
function renderCardsDone() {
  const s = S.session;
  setTitle("カード完了");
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
  app().innerHTML = `<div class="card"><b>進捗データ</b><p class="small muted">記録 ${n} 問。進捗はこのブラウザだけに保存されます。別の端末に移すときは書き出して読み込んでください。</p>
    <div class="row"><button id="exp">書き出す（JSON）</button><label class="row"><button id="impb">読み込む</button><input type="file" id="imp" accept=".json" hidden></label></div></div>
    <div class="card"><b>その他</b><div class="row" style="margin-top:8px"><button id="logout">パスワードを忘れさせる</button><button id="reset">進捗を全消去</button></div></div>
    <p class="small muted">データ更新: ${esc(S.index.built)}</p>`;
  $("#exp").onclick = () => {
    const blob = new Blob([JSON.stringify({ progress: S.progress, settings: S.settings }, null, 1)], { type: "application/json" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob);
    a.download = `med-quiz-progress-${new Date().toISOString().slice(0, 10)}.json`; a.click();
  };
  $("#impb").onclick = () => $("#imp").click();
  $("#imp").onchange = async (e) => {
    try {
      const d = JSON.parse(await e.target.files[0].text());
      // 回数の多い方を採用してマージ
      for (const [k, v] of Object.entries(d.progress || {})) if (!S.progress[k] || (v.n || 0) > (S.progress[k].n || 0)) S.progress[k] = v;
      save(LS.prog, S.progress); toast("読み込みました"); renderSettings();
    } catch { toast("読み込めませんでした"); }
  };
  $("#logout").onclick = () => { localStorage.removeItem(LS.pw); sessionStorage.removeItem(LS.pw); location.reload(); };
  $("#reset").onclick = () => { if (confirm("このブラウザの進捗をすべて消去します。よろしいですか？")) { S.progress = {}; save(LS.prog, {}); renderHome(); } };
}

// ---------------------------------------------------------------- keys & nav
$("#nav-home").onclick = renderHome;
$("#nav-settings").onclick = renderSettings;
document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT" || e.metaKey || e.ctrlKey) return;
  const s = S.session;
  if (S.view === "quiz" && s) {
    const q = s.qs[s.i];
    if (e.key === "Enter") { e.preventDefault(); if (q.kind === "written") { if (!s.answered) { s.answered = true; renderQuestion(); } } else s.answered ? next() : submit(); return; }
    if (e.key.toLowerCase() === "h" && !s.answered && q.hint) { s.hint = true; renderQuestion(); return; }
    const k = e.key.toLowerCase();
    const idx = "abcdefghij".indexOf(k) >= 0 ? "abcdefghij".indexOf(k) : "123456789".indexOf(k);
    if (idx >= 0 && q.options[idx]) choose(q.options[idx].id);
  } else if (S.view === "cards" && s) {
    if (e.key === " ") { e.preventDefault(); s.flipped = !s.flipped; renderCard(); }
    if (s.flipped && e.key === "1") $("#no")?.click();
    if (s.flipped && e.key === "2") $("#yes")?.click();
  }
});

boot();
