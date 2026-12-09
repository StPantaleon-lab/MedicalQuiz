-- 医学クイズ Worker（D1）
CREATE TABLE IF NOT EXISTS progress (
  user TEXT NOT NULL,
  qid  TEXT NOT NULL,
  rec  TEXT NOT NULL,          -- {n, ok, ng, box, due, res, last}
  n    INTEGER NOT NULL DEFAULT 0,
  last INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (user, qid)
);

CREATE TABLE IF NOT EXISTS overrides (     -- サイトで直した問題（AI修正・手修正）
  qid      TEXT PRIMARY KEY,
  data     TEXT NOT NULL,
  kind     TEXT NOT NULL,                  -- ai / manual
  raw_hash TEXT,
  by       TEXT,
  at       INTEGER
);

CREATE TABLE IF NOT EXISTS reports (       -- 「形式の不備」報告
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  qid      TEXT NOT NULL,
  subject  TEXT,
  label    TEXT,
  comment  TEXT,
  raw_hash TEXT,
  by       TEXT,
  at       INTEGER,
  status   TEXT DEFAULT 'open'
);

CREATE TABLE IF NOT EXISTS supplements (   -- AIとのやりとりから保存した補足
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  subject TEXT NOT NULL,
  qid     TEXT,
  unit    TEXT,
  title   TEXT,
  body    TEXT NOT NULL,
  by      TEXT,
  at      INTEGER,
  merged  INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ask_count (
  user TEXT NOT NULL,
  day  TEXT NOT NULL,
  n    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (user, day)
);

CREATE TABLE IF NOT EXISTS users (          -- ユーザー名ごとの PIN（本人確認）
  user         TEXT PRIMARY KEY,
  pin_hash     TEXT NOT NULL,
  fails        INTEGER NOT NULL DEFAULT 0,
  locked_until INTEGER NOT NULL DEFAULT 0,
  at           INTEGER
);

CREATE TABLE IF NOT EXISTS qa_log (         -- AIに質問した履歴（復習用。shared=1 はみんなに匿名で公開）
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  user     TEXT NOT NULL,
  subject  TEXT NOT NULL,
  qid      TEXT,
  label    TEXT,
  unit     TEXT,
  question TEXT NOT NULL,
  answer   TEXT NOT NULL,
  at       INTEGER,
  shared   INTEGER NOT NULL DEFAULT 1,
  archived INTEGER NOT NULL DEFAULT 0,
  title    TEXT                           -- カードのタイトル（空なら質問文の先頭）
);
CREATE INDEX IF NOT EXISTS qa_log_user ON qa_log (user, subject, at);

CREATE TABLE IF NOT EXISTS slide_pins (     -- 「このページを関連スライドにする」（全員で共有）
  qid  TEXT PRIMARY KEY,
  file TEXT NOT NULL,
  page INTEGER NOT NULL,
  by   TEXT,
  at   INTEGER
);

CREATE TABLE IF NOT EXISTS contribs (         -- サイトから追加されたデータ（xlsx / pdf）。publish 時に取り込む
  id           TEXT PRIMARY KEY,
  user         TEXT NOT NULL,                 -- 追加したユーザー
  subject      TEXT NOT NULL,                 -- 入れる分野（移動するとここが変わる）
  orig_subject TEXT,
  note         TEXT,
  files        TEXT,                          -- JSON [{name,size,ok}]（本体は KV の contrib:<id>:<n>）
  status       TEXT NOT NULL,                 -- uploading / pending / active / failed / removed
  n_q          INTEGER DEFAULT 0,             -- 取り込めた問題数
  n_new        INTEGER DEFAULT 0,             -- そのうち新しい問題
  n_merged     INTEGER DEFAULT 0,             -- 既存の問題と統合した数
  msg          TEXT,
  at           INTEGER,
  built        INTEGER,
  changed      INTEGER
);

CREATE TABLE IF NOT EXISTS memos (            -- 回答後のメモ（自分だけ）。refs は引用参照（スライド・AIの説明・ほかのメモ）の JSON
  user    TEXT NOT NULL,
  qid     TEXT NOT NULL,
  subject TEXT,
  body    TEXT,
  refs    TEXT,
  at      INTEGER,
  PRIMARY KEY (user, qid)
);

CREATE TABLE IF NOT EXISTS opt_pins (         -- 選択肢ごとの参考スライド（全員で共有）
  qid  TEXT NOT NULL,
  opt  TEXT NOT NULL,
  file TEXT NOT NULL,
  page INTEGER NOT NULL,
  by   TEXT,
  at   INTEGER,
  PRIMARY KEY (qid, opt)
);

CREATE TABLE IF NOT EXISTS memo_posts (       -- メモ（投稿形式。1問に何件でも。既定で全員に共有＝匿名）
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  user     TEXT NOT NULL,
  qid      TEXT NOT NULL,
  subject  TEXT,
  title    TEXT,
  body     TEXT,
  refs     TEXT,                              -- 引用・参照（スライド・資料・AIの説明・ほかのメモ・ファイル）の JSON
  shared   INTEGER NOT NULL DEFAULT 1,
  archived INTEGER NOT NULL DEFAULT 0,
  at       INTEGER,
  updated  INTEGER
);
CREATE INDEX IF NOT EXISTS memo_posts_q ON memo_posts (qid);

CREATE TABLE IF NOT EXISTS res_pins (         -- 資料群（スライド参照以外）ごとの「この問題の関連ページ」（全員で共有）
  qid TEXT NOT NULL,
  g TEXT NOT NULL,                             -- 資料群の key
  file TEXT NOT NULL,
  page INTEGER NOT NULL,
  by TEXT,
  at INTEGER,
  PRIMARY KEY (qid, g)
);
