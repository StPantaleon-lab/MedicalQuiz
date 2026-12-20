# 05 ビルドと publish の詳細設計（publish.sh・tools/*.py）

関数ごとの説明と行番号は `付録_関数一覧.md` の「ビルド」。

## 1. publish.sh の流れ

| 順 | 処理 | 主な関数・コマンド |
|---|---|---|
| 1 | 引数を読む（科目名・ファイル名・オプション） | 「引数」の区切り |
| 2 | `.env` を読む | `load_env` |
| 3 | 1回で終わる操作：`--new-site`・`--sites`・`--init`・`--memos`（AI補修メモの zip）・`--reset-pin`・`--init-worker`・`--auto-on/off`・`--storage` | `new_site`・`do_init`・`init_worker` |
| 4 | ~/Downloads から学習ノートを取り込む（`notes/〔科目〕_学習ノート.xlsx`）。`--remove` で外す | `find_download_dir`・`resolve_file`・`subject_of` |
| 5 | Python の環境（.venv）を用意 | `ensure_venv` |
| 6 | 同時実行の鍵（`.cache/publish.lock`、fd 9。子プロセスに引き継ぐ） | `flock -n 9` |
| 7 | `--if-pending`：取り込み待ち・取り直しの予約・自動生成の設定変更・監視の変化がなければ終わる | Python で Worker に問い合わせ |
| 8 | Worker に AI のキーを入れる（変わったときだけ）・R2 の用意・Worker のコードが変わっていれば再デプロイ | `sync_secrets`・`ensure_r2`・`maybe_redeploy_worker` |
| 9 | 資料の同期（Drive・家のサーバー。届かなければ前回の分で続ける） | `tools/resources.py sync`・`sync_slides` |
| 10 | 複数サイトの一覧を書く | `site_sync` |
| 11 | ビルド | `tools/build.py` |
| 12 | `--preview` ならローカルで開いて終わる | `http.server` |
| 13 | 公開してはいけないもの（notes・slides・.cache・.env など）を .gitignore に足し、未 push のコミットに入っていればまとめ直す | 「push」の区切り |
| 14 | 100MB を超えるファイルの確認 | |
| 15 | push（DNS などの一時的な失敗は数回やり直す。https がだめなら SSH） | |
| 16 | Pages の反映を待つ（`--no-wait` で待たない） | |

## 2. build.py の流れ（`main`）

1. 引数・`.env`・前回の目次と送信済みの控え（`.cache/sent.json`）を読む。`notes/` の最新のノートを選び、「過去問ログ」シートのあるもの（資格の学習まとめ）は `shikaku.expand` で試験ごとのノート（`.cache/shikaku/`）に置き換える。鍵の salt は前回と同じものを使う（入れ替わり中に新旧が混ざっても読めるように）。
2. Worker からまとめて取る（`Remote.export`：修正版・報告・補足・進捗）。パスワードのハッシュと持ち主を送る（`push_access`）。
3. スプレッドシート監視（`sheetwatch.collect`）。
4. 資料を全科目ぶん読む：スライド参照（`slides/`）とほかの資料群（`resources/`）。科目は「フォルダ名・ファイル名 → 内容 → 同じフォルダの多数派」で自動で決め、サイトの手動割当で上書き（`resources.effective`）。講義の推定（`slides.assign_lectures`）。全ページの索引（`slides.GlobalIndex`）。
5. 科目ごと（`notes/` の最新のノート。`pick_latest`）：
   1. ノートを読む（`notebook.load_notebook`）：問題解説・オリジナル（名前に「オリジナル」を含むシート全部）・講義まとめ・見取り図・検査の流れ。
   2. オリジナル問題の自動生成（`qgen.QGen`）。
   3. 講義スライド内の問題（`lecq`）と図の切り出し。
   4. 検証（`notebook.validate`）→ 失敗したものだけ AI 補修（`ai_fix.AI`）→ AI補修メモ（`memos.Memos`）。
   5. 追加データ（`contrib.load_batch`・`pdfq.parse_pdf_set`）を読んで整理・AI 補修。
   6. 統合（`merge.Merger`）：同じ問題をまとめ、解説を提供元ごとに残す。
   7. サイトの修正版を当てる（`apply_override`、元の行のハッシュが同じときだけ）。
   8. 問題と資料ページの対応（`slides.match_question`）と、選択肢ごとの参考スライド（前回の結果を使い、増えたページだけ調べる）。
   9. 公開用の形（`Question.public`）にして暗号化（`seal`）。約 40MB ごとに分割。R2 があれば R2、なければ `docs/data/`。
   10. AI 質問の文脈を送る（`push_context`）。AI 補足を xlsx に書き出す（`write_supplements`）。
   11. 失敗した科目は前回のデータのまま公開する。
6. 古い科目データを掃除する。
7. 資料の一覧（`cfg/resfiles`）と置き場所（KV・R2・抜粋。`resources.make_excerpt`）。科目の決まらない資料は置かない（一覧には出す）。
8. 全科目検索の文字（`/admin/stext2/`）と読めなかった資料の一覧。
9. 単語帳：`load_glossary(notes)`（学習ノートの `用語集` シート ＋ `glossary/*.json`）→ `Remote.put_gloss`（中身のハッシュで差分だけ）。
10. 目次 `docs/data/meta.json`（salt・検査用データ・暗号化した科目一覧・タイトル）を書く。
11. 問題の画像を送る（`media`）・追加データの結果を書き戻す（`contrib_report`）・取り込まれた報告を閉じる。
12. `.cache/build_report.txt` に一覧（AI 補修・統合・失敗・資料の対応の根拠など）と、段階ごとの時間。

- Worker に送るものは、前回と同じ中身なら送らない（`send_once(name, payload, fn)`：`.cache/sent.json` のハッシュ）。
- `import netfix` で DNS の一時的な失敗に強くしている（build.py・remote.py・resources.py など）。

## 3. モジュール

| ファイル | 役割 | 主な入口 |
|---|---|---|
| `notebook.py` | ノートのシートを探し（名前の一部）、見出しから列の意味を決め（`map_columns`。分からなければ AI）、行を問題にする。問題文から選択肢を切り出す・正解欄の多様な書き方・1行に複数問・正誤問題・類題・版ごとの正解など、AI補修メモから足したルールの集まり。`用語集` シートも読む | `load_notebook`・`validate`・`load_glossary_sheet` |
| `shikaku.py` | 資格の学習まとめの過去問ログを試験ごとに分け、医学のノートと同じ形（問題解説＋講義スライドまとめ）にする。単元＝参照シート、単元の中身＝参照シートの文字。要約だけの行は出題しない | `expand`・`read_log` |
| `ai_fix.py` | 失敗した問題だけを AI へ（まとめて送る・キャッシュ・同じ AI が `AI_FAIL_STOP` 回失敗したら止める） | `AI` |
| `merge.py` | 出典キー（回・問番号）と内容キーで同じ問題をまとめる。選択肢記号をそろえて解説を残す | `Merger` |
| `contrib.py` | サイトからの追加データを取り、資料か問題かを振り分ける | `fetch`・`load_batch` |
| `pdfq.py` | PDF の試験問題（問題冊子・別冊（画像）・○×・計算・正答表）をルールで問題に | `parse_pdf_set` |
| `lecq.py` | 講義まとめの「引用・解説」列の埋め込み問題 | `lecture_questions` |
| `qgen.py` | 資料の断片から原案 → 仕上げの2段階で問題を作る | `QGen` |
| `slides.py` | 資料の文字（PDF・pptx・txt）、講義の推定、2文字組の TF-IDF でページを探す | `load_folder`・`assign_lectures`・`GlobalIndex`・`match_question` |
| `resources.py` | 資料群の設定（`RESOURCES`）・取得（Drive・WebDAV・Nextcloud・手元）・科目の割当・抜粋 PDF・表 | `sync_all`・`auto_assign`・`effective`・`make_excerpt`・`make_table` |
| `sheetwatch.py` | 監視しているスプレッドシートを xlsx で取り、変わっていれば問題に | `collect`・`check_changed` |
| `remote.py` | Worker の管理 API・AI 質問の文脈・AI 補足の xlsx | `Remote`・`notebook_text`・`slides_text`・`write_supplements` |
| `media.py` | 問題の画像の縮小・形式・ID | `Media` |
| `memos.py`・`replay_memos.py` | AI が直したケースを記録し、Claude にルール化してもらう。ルール追加後に読み直して確かめる | `Memos`・`replay_memos.py --all --mark` |
| `ocr.py` | 文字のない PDF に OCR（tesseract） | `ensure_text` |
| `netfix.py` | `socket.getaddrinfo` の置き換え（待ってやり直し → 覚えている IP） | import するだけ |
| `gdrive_fetch.py`・`storage.py` | Drive の共有リンクから取得・置き場所の表示 | `main` |
| `gen_spec.py` | 付録_関数一覧.md を作る | `main` |

## 4. AI補修メモの流れ

1. ビルドで AI が直した問題 → `ai_memos/〔科目〕/*.md`（1行目 `<!-- STATUS: 未対応 -->`）。
2. `./publish.sh --memos` → zip → Claude に「ルール化して」。
3. ルールを `notebook.py` に足す → `tools/replay_memos.py` で読み直し、直ったものは `対応済み`、ルール化しないものは `対応不要`。
4. 確認：対応済みの古いメモと、既存のノートの全問題が変わらないこと（正しく読めていた問題を変えない）。
