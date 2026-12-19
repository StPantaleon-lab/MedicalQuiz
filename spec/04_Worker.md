# 04 Worker の詳細設計（worker/src/index.js）

Cloudflare Worker 1本。D1（`DB`）・KV（`KV`）・R2（`R2`、任意）を使う。
API の一覧（パス・メソッド・説明・行番号）は `付録_関数一覧.md` の「Worker の入口（API）」。

## 1. 入口（`fetch`）

```
OPTIONS            → CORS の応答
/admin/…           → admin()   publish から（Authorization: Bearer ADMIN_TOKEN）
/data/〔名前〕 GET → siteData() R2 の暗号化済み科目データ（認証なし。中身は暗号化済み）
/api/…             → api()     利用者から（auth() で確認）
```

- 応答には、許可したサイト（`ALLOWED_ORIGINS`）からのときだけ CORS を付ける（`corsHeaders`）。
- エラーは `fail(status, message)` で投げ、`{error}` の JSON で返す。

## 2. 利用者の認証（`auth`）

1. `X-Access` の SHA-256 が KV の `cfg:access_hash` と一致するか（サイトのパスワードを知っているか）。
2. `X-User`（ユーザー名）と `X-Pin`（PIN トークン）を `users` 表と比べる。続けて失敗するとしばらくロック。
3. PIN が未登録なら `/ping`・`/pin` だけ通す。
- ノートの持ち主（KV の `cfg:owner`）だけが使える操作：スプレッドシート監視・AI の切り替え・資料の取り直し・追加データの管理など。

## 3. 機能ごとの処理

| 機能 | 入口 | 表・キー | 要点 |
|---|---|---|---|
| 進捗 | `/progress` | `progress` | GET は `since` 以降に変わった分を全員ぶん。POST は自分の分を upsert |
| PIN | `/ping`・`/pin` | `users` | 新規登録、または今の PIN が合えば変更 |
| 修正版 | `/overrides`・`/override` | `overrides` | `checkQuestion` で形を確かめて保存（`putOverride`）。`raw_hash` を一緒に保存 |
| 不備の報告 | `/report`・`/reports` | `reports`・`overrides` | AI でその場で直す（`aiFix`）か、報告だけ。報告の種類は先頭の［…］の印（`reportTag`・`parseTag`） |
| 問題の図 | `/qimg`・`/img/…` | KV `img:` | 上限時は D1 の `tmp_blobs` に一時保存（`putBlob`） |
| AI 補足 | `/supplement(s)` | `supplements` | publish で xlsx に書き出し、本体に取り込まれたら印 |
| AI への質問 | `/ask` | KV `ctx:〔科目〕`・`ask_count` | 科目の文脈を前置きにする。長すぎれば `fitCtx` で関係しそうな段落だけ。1日の回数の上限（`bump`） |
| AI の回答の保存 | `/qa` | `qa_log` | 共有・アーカイブは自分のものだけ |
| メモ | `/memoposts`・`/memopost`・`/memofile` | `memo_posts`・KV `mfile:` | 自分の分＋共有の分を返す。直す・消すは自分のものだけ |
| スライドのメモ | `/slidenotes`・`/slidenote` | `slide_notes` | 資料 ID・ページ・範囲（0〜1 の割合）・共有 |
| 📌・参考スライド | `/slidepin(s)`・`/optpin(s)`・`/respin(s)` | `slide_pins`・`opt_pins`・`res_pins` | 全員共有。publish は📌のページを抜粋 PDF に必ず入れる（/admin/pinpages） |
| 他の科目にも登録 | `/qlink(s)` | `q_links` | |
| 資料 | `/resfiles`・`/resassign`・`/slide/…`・`/fname(s)` | KV `cfg:resfiles`・`cfg:resassign`・`pdf:`・R2 `pdf/`・`file_names` | 割当はサイトで変えるとすぐ反映。PDF は KV（分割）か R2 から返す |
| 全科目のスライド検索 | `/slidesearch` | `stext_chunks` | 1行＝1つの資料の最大40ページ分 |
| 単語帳 | `/gloss` | `gloss` | GET は全語。PUT は `src='user'` で upsert（英語 `en` を含む）。DELETE は消した印 |
| データの追加 | `/contrib…` | `contribs`・KV `contrib:` | 20MB ずつ分けて受け取る。publish が取り込んで結果を書き戻す |
| スプレッドシート監視 | `/watch` | KV `cfg:watch`・`cfg:watch_found` | 持ち主だけ |
| オリジナル問題の設定 | `/qgen` | KV `cfg:qgen` | |
| 資料の問題・取り直し | `/slideproblems`・`/refetch` | KV `cfg:slide_problems`・`cfg:refetch` | |
| AI の切り替え | `/aicfg` | KV `cfg:ai` | 持ち主だけ |
| リンクの情報 | `/linkinfo` | — | ページのタイトルとサムネイル（`linkInfo`） |

## 4. publish からの入口（admin）

| 入口 | 用途 |
|---|---|
| `/config` | パスワードのハッシュ・持ち主 |
| `/export` | 修正版・報告・補足・進捗などをまとめてビルドに渡す |
| `/context/〔科目〕` | AI 質問の文脈 |
| `/pdf/…`・`/pdfs` | 資料を KV に置く・消す・一覧（一覧の更新はまとめて1回） |
| `/r2`・`/r2/…` | R2 の資料と使用量 |
| `/site`・`/site/…` | R2 の科目データ |
| `/img/…`・`/imgs` | 問題の画像 |
| `/cfg/〔名前〕` | 汎用データ（資料の一覧・検索用の文字・読めなかった資料・取り直し・資料・自動生成の設定） |
| `/stext2/〔科目〕` | 全科目検索の文字の差分更新 |
| `/gloss` | 単語帳の seed：GET＝`{id, src, h}`、POST `{put, del}`＝差分。`WHERE gloss.src = 'seed'` なので、サイトで直した語は上書きしない |
| `/pinpages` | 📌 されたページ（抜粋に必ず入れる） |
| `/flush` | D1 に一時保存した画像・添付を KV に移す |
| `/contrib`・`/contrib/…`・`/contrib/report` | 追加データの取得と結果 |
| `/watch`・`/watch/report` | 監視の設定と結果 |
| `/supplements/merged`・`/reports/fix`・`/reports/close` | 補足の取り込み済み・報告の修正・報告を閉じる |
| `/pin/reset` | PIN の解除 |

## 5. 表の作り方と移行

- 基本の表は `schema.sql`（`--init-worker` で流す）。
- 後から足した表は、最初に使うときに `CREATE TABLE IF NOT EXISTS`（`extraMigrate`・`contribMigrate`・`tmpInit` など。1つの isolate で1回）。
- 列を足すときは `ALTER TABLE … ADD COLUMN` を try で実行（例：`ensureGloss` の `gloss.en`）。

## 6. KV 上限時の一時保存

- `putBlob`：KV に置けなければ D1 の `tmp_blobs` に約1MB ずつ分けて置き、false を返す。
- `kget`・`kgetBuf`：一時保存中のほうが新しいので、D1 → KV の順に探す。`kdel` は両方から消す。
- 次の publish の `/admin/flush` で KV に移す。

## 7. AI

- `aiProv`：Groq・Shaar・DeepSeek の接続先（キーがある AI だけ）。`aiOrder`：`cfg:ai` を先頭に、残りを決まった順で。
- `deepseek`（名前は昔のまま）：順に試し、失敗したら次の AI。ストリーミングと JSON 出力に対応。
- プロンプト：`FIX_SYSTEM`（形式を作り直す）・`CORRECT_SYSTEM`（内容の訂正）・`ASK_SYSTEM`（チューター）。形式の種類は `FORMATS`。
- 文脈の上限：`CTX_LIMIT`（AI ごと）。

## 8. 変数（wrangler.toml・secret）

| 名前 | 用途 |
|---|---|
| `ALLOWED_ORIGINS` | CORS を許すサイト |
| `ASK_DAILY_LIMIT` | AI 質問の1日の上限 |
| `DEEPSEEK_MODEL` ほか AI のモデル・URL | AI |
| `ADMIN_TOKEN`（secret） | publish の認証 |
| AI のキー（secret） | publish.sh が .env から入れる（変わったときだけ） |
| `R2_MAX_GB` | R2 に置ける上限 |
