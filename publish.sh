#!/usr/bin/env bash
# 学習ノートを ~/Downloads から取り込み → 問題データを作って暗号化 → GitHub に push（Pages に反映）
#
#   ./publish.sh 消化器 公衆衛生学        # 科目名（ファイル名の一部）で最新の xlsx を探す
#   ./publish.sh "消化器_学習ノート (3).xlsx"  # ファイル名・パス指定も可
#   ./publish.sh                         # 取り込みなしで再ビルドして push（設定変更後など）
#
# オプション:
#   --init      初回セットアップ（.env 作成・GitHub リポジトリ作成・Pages 有効化）
#   --init-worker  Cloudflare Worker（同期・不備報告・AI質問）を作成してデプロイ
#   --no-ai     DeepSeek を呼ばない（キャッシュ済みの補修結果は使う）
#   -n, --no-push  ビルドだけして push しない
#   --preview   ビルド後にローカルでサイトを開く（http://localhost:8000）
#   --remove 科目  その科目をサイトから外す
#   --refresh-slides  講義資料を Drive から取り直す（既定は手元にあるファイルを飛ばす）
#   --refetch 名前の一部  そのファイルだけ Drive から取り直す（読み込まれないファイル用。複数回指定可）
#   --retry-ai     前回まで AI 補修に失敗し続けた問題も、もう一度 AI に送る
#   --memos        AI補修メモ（ai_memos/）を Claude に渡す zip にまとめる
#   --reset-pin 名前  そのユーザー名の PIN を解除（次のログインで再設定）
#   --no-wait   push 後に Pages の反映完了を待たない
#   --if-pending  サイトから追加されたデータが「取り込み待ち」のときだけ実行（cron で定期実行する用）
#   --auto-on [分]  上の --if-pending を、このパソコンで定期実行する（既定 30 分ごと。cron に登録）
#   --auto-off      定期実行をやめる
#   --storage       資料をどこに置いたか（Worker・R2・抜粋）を表示する
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"   # sites/〔名前〕/publish.sh（リンク）から呼ばれたときは、そのサイトのフォルダ
cd "$ROOT"
export SITE_ROOT="$ROOT"       # Python 側も、このフォルダの notes/・slides/・.cache/ を使う
MAIN="$ROOT"; [[ -f .site_parent ]] && MAIN="$(cat .site_parent)"   # 本体（コードの置き場所）
export SITE_NAME="main"; [[ "$MAIN" != "$ROOT" ]] && SITE_NAME="$(basename "$ROOT")"

c_ok() { printf '\033[32m%s\033[0m\n' "$*"; }
c_warn() { printf '\033[33m%s\033[0m\n' "$*"; }
die() { printf '\033[31mエラー: %s\033[0m\n' "$*" >&2; exit 1; }

load_env() {
  if [[ -f .env ]]; then
    # Windows 形式の改行（CRLF）だと値の末尾に見えない文字が付き、リポジトリ名などが壊れる → 直しておく
    if grep -q $'\r' .env; then sed -i 's/\r$//' .env; c_warn ".env の改行コード（CRLF）を直しました"; fi
    set -a; # shellcheck disable=SC1091
    . ./.env; set +a
  fi
}

# ---------------------------------------------------------------- 引数
INIT=0 INITW=0 NOAI=0 NOPUSH=0 PREVIEW=0 NOWAIT=0 AUTO="" AUTOMIN=30 STORAGE=0
REMOVE=() ARGS=() RESETPIN="" MEMOS=0 REFRESH_SLIDES="" IFPENDING=0 REFETCH="" NEWSITE="" NEWTITLE="" SITES=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --init) INIT=1 ;;
    --init-worker) INITW=1 ;;
    --new-site) shift; NEWSITE="${1:?--new-site にはサイトの名前（英数字）が必要です}"; if [[ -n "${2:-}" && "${2:0:2}" != "--" ]]; then NEWTITLE="$2"; shift; fi ;;
    --site) shift; s_="${1:?--site にはサイトの名前が必要です}"; shift
            [[ -x "$MAIN/sites/$s_/publish.sh" ]] || die "サイト「$s_」がありません（./publish.sh --new-site $s_ で作れます）"
            exec "$MAIN/sites/$s_/publish.sh" "$@" ;;
    --sites) SITES=1 ;;
    --no-ai) NOAI=1 ;;
    -n|--no-push) NOPUSH=1 ;;
    --preview) PREVIEW=1; NOPUSH=1 ;;
    --no-wait) NOWAIT=1 ;;
    --memos) MEMOS=1 ;;
    --if-pending) IFPENDING=1 ;;
    --storage) STORAGE=1 ;;
    --auto-on) AUTO=on; if [[ "${2:-}" =~ ^[0-9]+$ ]]; then AUTOMIN="$2"; shift; fi ;;
    --auto-off) AUTO=off ;;
    --retry-ai) export AI_RETRY_FAILED=1 ;;
    --refresh-slides) REFRESH_SLIDES=1 ;;
    --refetch) shift; REFETCH="${REFETCH:-}${REFETCH:+;}${1:?--refetch には名前の一部が必要です}" ;;
    --reset-pin) shift; RESETPIN="${1:?--reset-pin にはユーザー名が必要です}" ;;
    --remove) shift; REMOVE+=("${1:?--remove には科目名が必要です}") ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) ARGS+=("$1") ;;
  esac
  shift
done

# ---------------------------------------------------------------- Python 環境
ensure_venv() {
  if [[ ! -x .venv/bin/python ]]; then
    echo "Python 仮想環境を作成します…"
    python3 -m venv .venv 2>/dev/null || die "python3-venv が必要です: sudo apt install python3-venv"
  fi
  if [[ ! -f .venv/.req-ok || tools/requirements.txt -nt .venv/.req-ok ]]; then
    .venv/bin/pip install -q --upgrade pip
    .venv/bin/pip install -q -r tools/requirements.txt
    touch .venv/.req-ok
  fi
}

# ---------------------------------------------------------------- 初回セットアップ
do_init() {
  command -v gh >/dev/null || die "GitHub CLI (gh) が必要です: sudo apt install gh → gh auth login"
  gh auth status >/dev/null 2>&1 || die "gh auth login を先に実行してください"
  if [[ ! -f .env ]]; then
    cp .env.example .env
    read -rp "GitHub のリポジトリ（組織名/リポジトリ名。例: my-org/med-quiz）: " repo
    read -rsp "サイトのパスワード（8文字以上・長めを推奨）: " pw; echo
    [[ ${#pw} -ge 8 ]] || die "パスワードは8文字以上にしてください"
    read -rsp "DeepSeek API キー（空欄なら AI 補修なし）: " key; echo
    python3 - "$repo" "$pw" "$key" <<'PY'
import sys, re, pathlib
p = pathlib.Path(".env"); s = p.read_text()
q = lambda v: "'" + v.replace("'", "'\\''") + "'"
for k, v in zip(["GITHUB_REPO", "QUIZ_PASSWORD", "DEEPSEEK_API_KEY"], sys.argv[1:]):
    s = re.sub(rf"(?m)^{k}=.*$", lambda m: f"{k}={q(v)}", s)
p.write_text(s)
PY
    chmod 600 .env
    c_ok ".env を作成しました（git には入りません）"
  fi
  load_env
  [[ -n "${GITHUB_REPO:-}" ]] || die ".env の GITHUB_REPO を設定してください"
  ensure_venv
  mkdir -p notes
  if [[ ! -d .git ]]; then git init -q -b main; fi
  if ! ls notes/*.xlsx >/dev/null 2>&1 && [[ ${#ARGS[@]} -eq 0 ]]; then
    c_warn "notes/ が空です。最初の科目を指定して再実行すると問題データも入ります: ./publish.sh 消化器"
  fi
  if ! git remote get-url origin >/dev/null 2>&1; then
    if ! gh repo view "$GITHUB_REPO" >/dev/null 2>&1; then
      gh repo create "$GITHUB_REPO" --public --description "医学クイズ（問題データは暗号化済み）" >/dev/null
      c_ok "リポジトリ $GITHUB_REPO を作成しました"
    fi
    git remote add origin "$(remote_url "${GIT_REMOTE:-https}")"
  fi
}

remote_url() {  # 送り先の URL（ssh か https）
  if [[ "$1" == ssh ]]; then echo "git@github.com:$GITHUB_REPO.git"; else echo "https://github.com/$GITHUB_REPO.git"; fi
}

check_remote() {  # 送り先の URL が壊れていたら直す（改行・空白などの見えない文字、.env の GITHUB_REPO との食い違い）
  [[ -n "${GITHUB_REPO:-}" ]] || return 0
  local cur want proto=https
  cur="$(git remote get-url origin 2>/dev/null || true)"
  [[ "$cur" == git@* || "$cur" == ssh://* ]] && proto=ssh
  [[ -n "${GIT_REMOTE:-}" ]] && proto="$GIT_REMOTE"
  want="$(remote_url "$proto")"
  if [[ -z "$cur" ]]; then git remote add origin "$want"; return 0; fi
  local c="${cur%.git}" r="$GITHUB_REPO"
  # 見えない文字が入っている／別のリポジトリを指している／.env で方式（GIT_REMOTE）を指定した → 作り直す（それ以外はそのまま）
  if [[ "$cur" =~ [[:space:]] ]] || [[ "${c,,}" != *"/${r,,}" && "${c,,}" != *":${r,,}" ]] \
     || [[ -n "${GIT_REMOTE:-}" && ( ( "$GIT_REMOTE" == ssh && "$cur" == https://* ) || ( "$GIT_REMOTE" == https && "$cur" != https://* ) ) ]]; then
    git remote set-url origin "$want"
    c_warn "送り先の URL を直しました: $want"
  fi
}

ssh_ok() {  # GitHub に SSH でつながるか（鍵が登録してあるか）
  local o; o="$(timeout 20 ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -T git@github.com 2>&1 || true)"
  grep -q "successfully authenticated" <<<"$o"
}

enable_pages() {
  command -v gh >/dev/null || return 0
  if ! timeout 20 gh api "repos/$GITHUB_REPO/pages" >/dev/null 2>&1; then
    timeout 20 gh api -X POST "repos/$GITHUB_REPO/pages" -f "source[branch]=main" -f "source[path]=/docs" >/dev/null \
      && c_ok "GitHub Pages を有効にしました（main ブランチの /docs）" \
      || c_warn "Pages を自動で有効にできませんでした。Settings → Pages → Deploy from a branch → main /docs を選んでください"
  fi
}

# ---------------------------------------------------------------- Cloudflare Worker
WRANGLER=(npx -y wrangler@4)
set_env() {  # .env の KEY を書き換え（なければ追加）
  python3 - "$1" "$2" <<'PY'
import sys, re, pathlib
k, v = sys.argv[1], sys.argv[2]
p = pathlib.Path(".env"); s = p.read_text() if p.exists() else ""
line = f"{k}='" + v.replace("'", "'\\''") + "'"
s = re.sub(rf"(?m)^#?\s*{k}=.*$", lambda m: line, s) if re.search(rf"(?m)^#?\s*{k}=", s) else s.rstrip("\n") + "\n" + line + "\n"
p.write_text(s)
PY
}

init_worker() {
  command -v npx >/dev/null || die "Node.js（npx）が必要です: sudo apt install nodejs npm"
  load_env
  cd worker
  "${WRANGLER[@]}" whoami >/dev/null 2>&1 || "${WRANGLER[@]}" login
  local name="${WORKER_NAME:-med-quiz-api}"
  if [[ ! -f wrangler.toml ]]; then
    echo "D1 データベースを作成…"
    local d1; d1="$("${WRANGLER[@]}" d1 create "$name" 2>&1 || true)"
    local d1id; d1id="$(grep -oE 'database_id"?[[:space:]]*[=:][[:space:]]*"[0-9a-f-]{36}"' <<<"$d1" | grep -oE '[0-9a-f-]{36}' | head -1)"
    if [[ -z "$d1id" ]]; then  # 既にある場合
      d1id="$("${WRANGLER[@]}" d1 list --json 2>/dev/null | python3 -c "import sys,json;print(next((d['uuid'] for d in json.load(sys.stdin) if d['name']=='$name'),''))")"
    fi
    [[ -n "$d1id" ]] || die "D1 の作成に失敗しました: $d1"
    echo "KV を作成…"
    local kv; kv="$("${WRANGLER[@]}" kv namespace create "${name}-kv" 2>&1 || true)"
    local kvid; kvid="$(grep -oE 'id"?[[:space:]]*[=:][[:space:]]*"[0-9a-f]{32}"' <<<"$kv" | grep -oE '[0-9a-f]{32}' | head -1)"
    if [[ -z "$kvid" ]]; then
      kvid="$("${WRANGLER[@]}" kv namespace list 2>/dev/null | python3 -c "import sys,json;print(next((d['id'] for d in json.load(sys.stdin) if d['title'].endswith('${name}-kv')),''))")"
    fi
    [[ -n "$kvid" ]] || die "KV の作成に失敗しました: $kv"
    local owner="${GITHUB_REPO%%/*}"
    sed -e "s/__NAME__/$name/g" -e "s#__ORIGINS__#https://${owner,,}.github.io#" -e "s/__MODEL__/${DEEPSEEK_MODEL:-deepseek-v4-flash}/" \
        -e "s/__D1_ID__/$d1id/" -e "s/__KV_ID__/$kvid/" wrangler.toml.tmpl > wrangler.toml
  fi
  "${WRANGLER[@]}" d1 execute "$name" --remote --file=schema.sql -y >/dev/null
  [[ -n "${DEEPSEEK_API_KEY:-}" ]] && printf '%s' "$DEEPSEEK_API_KEY" | "${WRANGLER[@]}" secret put DEEPSEEK_API_KEY >/dev/null
  local admin="${WORKER_ADMIN_TOKEN:-}"
  if [[ -z "$admin" ]]; then admin="$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"; fi
  printf '%s' "$admin" | "${WRANGLER[@]}" secret put ADMIN_TOKEN >/dev/null
  local out; out="$("${WRANGLER[@]}" deploy 2>&1)" || die "デプロイに失敗しました: $out"
  local url; url="$(grep -oE 'https://[a-zA-Z0-9.-]+\.workers\.dev' <<<"$out" | head -1)"
  cd "$ROOT"
  [[ -n "$url" ]] || die "Worker の URL を取得できませんでした: $out"
  set_env WORKER_URL "$url"; set_env WORKER_ADMIN_TOKEN "$admin"
  [[ -n "${NOTE_OWNER:-}" ]] || { read -rp "xlsx の演習記録を引き継ぐユーザー名（あなたがサイトで使う名前）: " own; set_env NOTE_OWNER "$own"; }
  worker_hash > .cache/worker.sha 2>/dev/null || { mkdir -p .cache; worker_hash > .cache/worker.sha; }
  c_ok "Worker をデプロイしました: $url"
}

worker_hash() { cat worker/src/*.js worker/schema.sql worker/wrangler.toml 2>/dev/null | sha1sum | cut -c1-12; }

ensure_r2() {  # .env に R2_BUCKET があれば、R2 のバケットを作って Worker につなぐ（大きな資料の置き場。合計 R2_MAX_GB まで）
  [[ -n "${R2_BUCKET:-}" && -f worker/wrangler.toml ]] || return 0
  local max="${R2_MAX_GB:-8}"
  if ! grep -q 'binding = "R2"' worker/wrangler.toml; then
    echo "R2 のバケット「$R2_BUCKET」を用意します…"
    local out; out="$(cd worker && "${WRANGLER[@]}" r2 bucket create "$R2_BUCKET" 2>&1)" || {
      grep -qi "already exists\|already own" <<<"$out" || {
        c_warn "R2 のバケットを作れませんでした。Cloudflare のダッシュボードで R2 を有効にしてから、もう一度 ./publish.sh を実行してください（それまでは R2 を使わずに続けます）
$out"; return 0; }
    }
    printf '\n[[r2_buckets]]\nbinding = "R2"\nbucket_name = "%s"\n' "$R2_BUCKET" >> worker/wrangler.toml
    rm -f .cache/worker.sha      # 設定を変えたので再デプロイ
  fi
  # 上限（GB）は Worker の変数にも入れる（Worker 側でも超える送信を断る）
  if ! grep -q "^R2_MAX_GB = \"$max\"" worker/wrangler.toml; then
    python3 - "$max" <<'PY2'
import re, sys, pathlib
p = pathlib.Path("worker/wrangler.toml"); s = p.read_text(); v = f'R2_MAX_GB = "{sys.argv[1]}"'
s = re.sub(r"(?m)^R2_MAX_GB = .*$", v, s) if re.search(r"(?m)^R2_MAX_GB = ", s) else s.replace("[vars]\n", "[vars]\n" + v + "\n", 1)
p.write_text(s)
PY2
    rm -f .cache/worker.sha
  fi
}

sync_secrets() {  # .env の AI のキーを Worker にも入れる（変わったときだけ）
  [[ -f worker/wrangler.toml ]] || return 0
  mkdir -p .cache
  local k v h
  for k in GROQ_API_KEY DEEPSEEK_API_KEY SHAAR_PUBLIC_KEY; do
    v="${!k:-}"; [[ -n "$v" ]] || continue
    h="$(printf '%s' "$v" | sha1sum | cut -c1-12)"
    [[ "$(cat ".cache/secret_$k" 2>/dev/null)" == "$h" ]] && continue
    local name="$k"; [[ "$k" == SHAAR_PUBLIC_KEY ]] && name=SHAAR_KEY
    if printf '%s' "$v" | (cd worker && "${WRANGLER[@]}" secret put "$name" >/dev/null 2>&1); then
      echo "$h" > ".cache/secret_$k"; c_ok "Worker に $name を設定しました"
    else
      c_warn "Worker に $name を設定できませんでした（サイトの AI 質問では使われません）"
    fi
  done
  # Shaar を外から届くアドレス（Tailscale Funnel など）で公開している場合だけ、Worker からも使う
  if [[ -n "${SHAAR_PUBLIC_URL:-}" ]] && ! grep -q "^SHAAR_URL = \"${SHAAR_PUBLIC_URL}\"" worker/wrangler.toml; then
    python3 - "$SHAAR_PUBLIC_URL" <<'PY2'
import re, sys, pathlib
p = pathlib.Path("worker/wrangler.toml"); s = p.read_text(); v = f'SHAAR_URL = "{sys.argv[1]}"'
s = re.sub(r"(?m)^SHAAR_URL = .*$", v, s) if re.search(r"(?m)^SHAAR_URL = ", s) else s.replace("[vars]\n", "[vars]\n" + v + "\n", 1)
p.write_text(s)
PY2
  fi
}

maybe_redeploy_worker() {  # Worker のコードが変わっていたら自動で再デプロイ
  [[ -f worker/wrangler.toml && -n "${WORKER_URL:-}" ]] || return 0
  local h; h="$(worker_hash)"
  [[ -f .cache/worker.sha && "$(cat .cache/worker.sha)" == "$h" ]] && return 0
  echo "Worker のコードが更新されているので再デプロイします…"
  (cd worker && "${WRANGLER[@]}" d1 execute "${WORKER_NAME:-med-quiz-api}" --remote --file=schema.sql -y >/dev/null && "${WRANGLER[@]}" deploy >/dev/null) \
    && { mkdir -p .cache; echo "$h" > .cache/worker.sha; c_ok "Worker 再デプロイ完了"; } || c_warn "Worker の再デプロイに失敗しました（cd worker && npx wrangler deploy）"
}

sync_slides() {  # 講義資料を Google Drive から取ってくる（任意）
  local root="${SLIDES_DIR:-slides}"
  # 取り直す指定: ./publish.sh --refetch "名前の一部"、またはサイトの設定画面の「読めなかった資料 → 取り直す」
  REFETCH_SITE="$( [[ -x .venv/bin/python && -n "${WORKER_URL:-}" ]] && .venv/bin/python tools/remote.py refetch-get 2>/dev/null || true)"
  REFETCH_PATS="${REFETCH:-}${REFETCH:+${REFETCH_SITE:+;}}${REFETCH_SITE}"
  [[ -n "$REFETCH_PATS" ]] && echo "取り直す資料: $REFETCH_PATS"
  export REFETCH_PATS
  # (1) 共有リンク: SLIDES_GDRIVE='成長と発達=https://drive.google.com/drive/folders/xxxx;消化器=https://drive.google.com/file/d/yyyy/view'
  #     リンクは「リンクを知っている全員が閲覧可」にしたフォルダまたはファイル。
  if [[ -n "${SLIDES_GDRIVE:-}" ]]; then
    ensure_venv
    local ent subj url
    IFS=';' read -ra ENTS <<<"$SLIDES_GDRIVE"
    for ent in "${ENTS[@]}"; do
      subj="${ent%%=*}"; url="${ent#*=}"; subj="$(xargs <<<"$subj")"; url="$(xargs <<<"$url")"
      [[ -n "$subj" && "$url" == http* ]] || { c_warn "SLIDES_GDRIVE の書式は『科目名=URL;科目名=URL』です: $ent"; continue; }
      [[ -f "notes/${subj}_学習ノート.xlsx" ]] || c_warn "SLIDES_GDRIVE の科目名「$subj」に一致するノート（notes/${subj}_学習ノート.xlsx）がありません。科目名はノートのファイル名の「_学習ノート」より前と同じにしてください"
      mkdir -p "$root/$subj"
      # Drive のフォルダ一覧の取得は時間がかかる（フォルダごとに通信する）ので、毎回はやらない。
      #   取りにいく条件: --refresh-slides / --refetch / 初回 / 前回から SLIDES_CHECK_HOURS（既定6）時間以上
      #                   / 取れなかったファイルがあり前回から1時間以上（.env に SLIDES_CHECK_HOURS=0 で毎回）
      local stamp="$root/$subj/.drive_checked" age_min=999999 need=1 failed_n=0
      [[ -f "$stamp" ]] && age_min=$(( ( $(date +%s) - $(stat -c %Y "$stamp") ) / 60 ))
      [[ -f "$root/$subj/.drive_status.json" ]] && failed_n="$(.venv/bin/python -c "import json,sys;print(len(json.load(open(sys.argv[1])).get('failed') or {}))" "$root/$subj/.drive_status.json" 2>/dev/null || echo 0)"
      if [[ -z "$REFRESH_SLIDES" && -z "$REFETCH_PATS" && $age_min -lt $(( ${SLIDES_CHECK_HOURS:-6} * 60 )) ]]; then
        need=0
        : "${failed_n:=0}"   # 取れなかったファイルは「取り直す」の指定でだけ取り直す
      fi
      if [[ $need -eq 0 ]]; then
        echo "講義資料: $subj は ${age_min} 分前に Drive を確認済みなので省きます（--refresh-slides で今すぐ確認）"
        continue
      fi
      echo "講義資料を取得: $subj ← $url"
      # gdown を直接使うと、フォルダ同士のショートカット（前期⇄後期など）で一覧取得が終わらないので包んで使う
      timeout 3600 .venv/bin/python tools/gdrive_fetch.py "$url" "$root/$subj" ${REFRESH_SLIDES:+--refresh} ${REFETCH_PATS:+--refetch "$REFETCH_PATS"} && touch "$stamp" || c_warn "取得に失敗: $subj（上のエラー文を確認）"
    done
    # サイトの設定画面で「取り直す」を押したものは、取り直しが済んだので指定を消す
    [[ -n "${REFETCH_SITE:-}" ]] && .venv/bin/python tools/remote.py refetch-done 2>/dev/null || true
  fi
  # (2) 非公開のまま使う場合: rclone（SLIDES_RCLONE='gdrive:フォルダ'。中は 科目名/ に分けておく）
  [[ -n "${SLIDES_RCLONE:-}" ]] || return 0
  command -v rclone >/dev/null || { c_warn "SLIDES_RCLONE が設定されていますが rclone がありません（sudo apt install rclone）"; return 0; }
  echo "講義資料を同期: $SLIDES_RCLONE → $root"
  rclone copy "$SLIDES_RCLONE" "$root" --drive-skip-shortcuts --include "*.{pdf,PDF,pptx,txt,md}" || c_warn "講義資料の同期に失敗しました"
}

# ---------------------------------------------------------------- ダウンロードからの取り込み
find_download_dir() {
  local cands=("${DOWNLOAD_DIR:-}" "$HOME/Downloads" "$HOME/Download" "$HOME/ダウンロード")
  command -v xdg-user-dir >/dev/null && cands+=("$(xdg-user-dir DOWNLOAD 2>/dev/null || true)")
  for d in "${cands[@]}"; do [[ -n "$d" && -d "$d" ]] && { echo "$d"; return; }; done
  return 1
}

subject_of() {  # "消化器_学習ノート (3).xlsx" → 消化器
  local base; base="$(basename "$1")"; base="${base%.xlsx}"
  sed -E 's/[[:space:]]*[(（][0-9]+[)）]$//; s/_?学習ノート.*$//; s/^[_ ]+|[_ ]+$//g' <<<"$base"
}

resolve_file() {
  local a="$1" dl="$2"
  [[ -f "$a" ]] && { echo "$a"; return; }
  [[ -f "$dl/$a" ]] && { echo "$dl/$a"; return; }
  find "$dl" -maxdepth 1 -type f -name "*${a}*.xlsx" ! -name '~$*' -printf '%T@\t%p\n' 2>/dev/null \
    | sort -nr | head -n1 | cut -f2-
}

# ---------------------------------------------------------------- 複数のサイト（同じ仕組み・別の中身）
# 本体のフォルダの sites/〔名前〕/ に、コードは本体へのリンク、中身（ノート・資料・.env・.cache）と公開用の docs/ は別に持つ。
# GitHub リポジトリ・Worker・パスワードもサイトごとに別。各サイトの docs/sites.json に一覧を書き、サイト間を行き来できる
new_site() {
  local name="$1" title="${2:-$1}" d="$MAIN/sites/$1"
  [[ "$name" =~ ^[a-z0-9][a-z0-9-]{1,30}$ ]] || die "サイトの名前は英小文字・数字・ハイフン（2〜31文字）にしてください（例: pharm, kokushi-review）"
  [[ -e "$d" ]] && die "sites/$name はもうあります"
  mkdir -p "$d/docs/data" "$d/worker" "$d/notes" "$d/slides" "$d/resources"
  ln -s "$MAIN/tools" "$d/tools"; ln -s "$MAIN/publish.sh" "$d/publish.sh"
  for f in src schema.sql wrangler.toml.tmpl; do ln -s "$MAIN/worker/$f" "$d/worker/$f"; done
  [[ -d "$MAIN/.venv" ]] && ln -s "$MAIN/.venv" "$d/.venv"
  cp "$MAIN/docs/index.html" "$MAIN/docs/app.js" "$MAIN/docs/style.css" "$d/docs/"; touch "$d/docs/.nojekyll"
  echo "$MAIN" > "$d/.site_parent"
  cp "$MAIN/.gitignore" "$d/.gitignore"; printf 'tools\n.site_parent\n' >> "$d/.gitignore"
  { cat "$MAIN/.env.example"; printf "\n# ---- このサイト（%s）\nSITE_TITLE='%s'\nWORKER_NAME=%s\n# 分野（AI の前置きの「医学」をこれに置き換える。医学のサイトなら空のまま）例: SITE_DOMAIN='資格試験'\nSITE_DOMAIN=''\n" "$name" "${title//\'/}" "${name}-quiz-api"; } > "$d/.env"
  chmod 600 "$d/.env"
  grep -qxF "sites/" "$MAIN/.gitignore" 2>/dev/null || echo "sites/" >> "$MAIN/.gitignore"
  site_register "$name" "$title" ""
  c_ok "サイト「$title」の箱を作りました: sites/$name/"
  echo "次の手順:
  1) sites/$name/.env の GITHUB_REPO（新しいリポジトリ名）と QUIZ_PASSWORD を書く
  2) ./publish.sh --site $name --init          （リポジトリと GitHub Pages）
  3) ./publish.sh --site $name --init-worker   （このサイト専用の Worker・D1・KV。名前は ${name}-quiz-api）
  4) sites/$name/notes/ にノート（〔科目〕_学習ノート.xlsx）を置いて ./publish.sh --site $name"
}
site_register() {  # sites/sites.json（本体のフォルダ）に、名前・タイトル・URL を書く
  # 一覧は毎回、本体と sites/*/ の .env（SITE_TITLE・SITE_URL）からも作り直す。
  # ファイルが壊れたり消えたりしても、ほかのサイトが一覧から落ちないように（消えていた件 2027-01）
  python3 - "$MAIN" "$1" "$2" "$3" <<'PY'
import json, re, sys, pathlib, os
main = pathlib.Path(sys.argv[1]); p = main / "sites" / "sites.json"; p.parent.mkdir(parents=True, exist_ok=True)
try: d = json.loads(p.read_text("utf-8"))
except Exception: d = []
if not isinstance(d, list): d = []
by = {x["name"]: x for x in d if isinstance(x, dict) and x.get("name")}
def env(f):
    out = {}
    try:
        for l in f.read_text("utf-8").splitlines():
            m = re.match(r"\s*(SITE_TITLE|SITE_URL)\s*=\s*(.*)$", l)
            if m: out[m.group(1)] = m.group(2).strip().strip("'\"")
    except Exception: pass
    return out
found = {"main": env(main / ".env")}
for dd in sorted((main / "sites").glob("*/")):
    if (dd / ".env").exists(): found[dd.name] = env(dd / ".env")
for n, e in found.items():
    x = by.setdefault(n, {"name": n})
    if e.get("SITE_TITLE") and not x.get("title"): x["title"] = e["SITE_TITLE"]
    if re.match(r"https?://", e.get("SITE_URL", "")): x["url"] = e["SITE_URL"]
name, title, url = sys.argv[2:5]
x = by.setdefault(name, {"name": name})
if title: x["title"] = title
if re.match(r"https?://", url or ""): x["url"] = url
for x in by.values():   # URL でないもの（gh のエラーの JSON など）は捨てる
    if x.get("url") and not re.match(r"https?://", x["url"]): x.pop("url")
out = sorted(by.values(), key=lambda x: (x["name"] != "main", x["name"]))
tmp = p.with_suffix(".tmp"); tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), "utf-8"); os.replace(tmp, p)
PY
}
site_sync() {  # 公開前: 本体と同じ画面のプログラムを使い、サイト一覧を docs/sites.json に書く
  if [[ "$MAIN" != "$ROOT" ]]; then
    cp "$MAIN/docs/index.html" "$MAIN/docs/app.js" "$MAIN/docs/style.css" docs/
  fi
  local me="$SITE_NAME"
  [[ "${SITE_URL:-}" =~ ^https?:// ]] || SITE_URL=""   # 以前 gh のエラーが SITE_URL に入ってしまったことがある
  # このサイトの URL がまだなければ、GitHub Pages から先に取っておく（一覧に URL のないサイトは出ないため）
  if [[ -z "${SITE_URL:-}" && -n "${GITHUB_REPO:-}" ]] && command -v gh >/dev/null; then
    echo "サイトの URL を GitHub に問い合わせています…"
    local u; u="$(timeout 20 gh api "repos/$GITHUB_REPO/pages" --jq .html_url 2>/dev/null || true)"
    [[ "$u" =~ ^https?:// ]] && { set_env SITE_URL "$u"; SITE_URL="$u"; }
  fi
  site_register "$me" "${SITE_TITLE:-医学クイズ}" "${SITE_URL:-}"
  [[ -f "$MAIN/sites/sites.json" ]] || return 0
  python3 - "$MAIN/sites/sites.json" docs/sites.json "$me" <<'PY'
import json, sys, pathlib
d = json.loads(pathlib.Path(sys.argv[1]).read_text("utf-8"))
import re
out = [{"name": x["name"], "title": x.get("title") or x["name"], "url": x.get("url", "") if re.match(r"https?://", x.get("url", "")) else "", "me": x["name"] == sys.argv[3]} for x in d]
p = pathlib.Path(sys.argv[2])
if len(out) > 1: p.write_text(json.dumps(out, ensure_ascii=False, indent=1), "utf-8")
elif p.exists(): p.unlink()
PY
}

# ================================================================= 本体
load_env
if [[ -n "$NEWSITE" ]]; then new_site "$NEWSITE" "$NEWTITLE"; exit 0; fi
if [[ $SITES -eq 1 ]]; then
  [[ -f "$MAIN/sites/sites.json" ]] && python3 -c "import json,sys;[print(f\"{x['name']:16} {x.get('title','')}  {x.get('url','')}\") for x in json.load(open(sys.argv[1]))]" "$MAIN/sites/sites.json" || echo "（まだほかのサイトはありません。./publish.sh --new-site 名前 \"タイトル\" で作れます）"
  exit 0
fi
[[ $INIT -eq 1 ]] && do_init
if [[ $MEMOS -eq 1 ]]; then
  [[ -d ai_memos ]] || die "ai_memos/ がまだありません（AI が補修したときに作られます）"
  n_open=$( (grep -rl --include='*.md' '^<!-- STATUS: 未対応' ai_memos || true) | wc -l)
  dl="$(find_download_dir || echo "$HOME")"
  out="$dl/med-quiz_AI補修メモ_$(date +%Y%m%d_%H%M).zip"
  command -v zip >/dev/null || die "zip が必要です: sudo apt install zip"
  cp tools/MEMOS_FOR_CLAUDE.md ./MEMOS_FOR_CLAUDE.md
  zip -qr "$out" MEMOS_FOR_CLAUDE.md ai_memos tools -x 'tools/__pycache__/*' 'tools/MEMOS_FOR_CLAUDE.md'
  rm -f ./MEMOS_FOR_CLAUDE.md
  c_ok "未対応 ${n_open} 件を含む zip を作りました: $out"
  echo "→ Claude のスレッドに添付して「AI補修メモをルール化して」と頼んでください。返ってきた zip をこのフォルダに上書きして ./publish.sh"
  exit 0
fi
if [[ -n "$RESETPIN" ]]; then
  load_env; [[ -n "${WORKER_URL:-}" ]] || die "WORKER_URL が未設定です（--init-worker）"
  curl -fsS -X POST "$WORKER_URL/admin/pin/reset" -H "Authorization: Bearer $WORKER_ADMIN_TOKEN" -H "User-Agent: med-quiz-publish/1.0" \
    -H 'content-type: application/json' -d "$(python3 -c 'import json,sys;print(json.dumps({"user":sys.argv[1]}))' "$RESETPIN")" >/dev/null \
    && c_ok "「$RESETPIN」の PIN を解除しました（次のログインで再設定）" || die "解除に失敗しました"
  exit 0
fi
[[ $INITW -eq 1 ]] && { ensure_venv; init_worker; }
load_env
[[ -n "${QUIZ_PASSWORD:-}" ]] || die ".env がありません。まず ./publish.sh --init を実行してください"
mkdir -p notes

IMPORTED=()
if [[ ${#ARGS[@]} -gt 0 ]]; then
  DL="$(find_download_dir)" || die "ダウンロードフォルダが見つかりません（.env の DOWNLOAD_DIR で指定できます）"
  for a in "${ARGS[@]}"; do
    f="$(resolve_file "$a" "$DL")"
    [[ -n "$f" ]] || die "「$a」に当たる xlsx が $DL にありません"
    s="$(subject_of "$f")"
    cp -p "$f" "notes/${s}_学習ノート.xlsx"
    touch "notes/${s}_学習ノート.xlsx"
    IMPORTED+=("$s")
    echo "取り込み: $(basename "$f") → notes/${s}_学習ノート.xlsx"
  done
fi
for r in "${REMOVE[@]}"; do
  rm -f "notes/${r}_学習ノート.xlsx" && echo "削除: $r"
  IMPORTED+=("-$r")
done

# ---------------------------------------------------------------- 定期実行（ほかの人がサイトから追加したデータを、自動で取り込む）
if [[ -n "$AUTO" ]]; then
  command -v crontab >/dev/null || die "crontab がありません: sudo apt install cron"
  tag="# med-quiz-auto $ROOT"
  cur="$(crontab -l 2>/dev/null | grep -vF "$tag" || true)"
  if [[ "$AUTO" == on ]]; then
    mkdir -p .cache
    # cron は PATH などがほぼ空なので、今の PATH と SSH エージェントを渡す
    line="*/$AUTOMIN * * * * cd \"$ROOT\" && PATH=\"$PATH\" ${SSH_AUTH_SOCK:+SSH_AUTH_SOCK=\"$SSH_AUTH_SOCK\" }flock -n .cache/auto.lock ./publish.sh --if-pending --no-wait >> .cache/auto.log 2>&1 $tag"
    printf '%s\n%s\n' "$cur" "$line" | sed '/^$/d' | crontab -
    c_ok "定期実行を登録しました（${AUTOMIN} 分ごと。取り込み待ちがあるときだけ publish します。記録: .cache/auto.log）"
    echo "  このパソコンが起きている間だけ動きます。やめるときは ./publish.sh --auto-off"
  else
    printf '%s\n' "$cur" | sed '/^$/d' | crontab -
    c_ok "定期実行をやめました"
  fi
  exit 0
fi

ensure_venv
if [[ $STORAGE -eq 1 ]]; then .venv/bin/python tools/storage.py; exit 0; fi
# publish は同時に1つだけ（手動と自動取り込みが重なると build.py が何個も動いてメモリ不足で止められる）。
# 鍵は本体のフォルダに1つだけ置き、すべてのサイト（med-quiz・judicial-quiz…）で共有する（サイトをまたいでも同時に1つ）。
# 以前は flock（ファイルの鍵）を使っていたが、鍵が子プロセスに引き継がれるため、publish の途中で起動して
# 残り続けるもの（git の認証キャッシュ・ssh の接続の使い回しなど）が鍵を持ったままになり、次の publish が始められなかった。
# いまは「動いている publish.sh の番号（PID）」をファイルに書き、その番号の publish.sh が生きているかで判断する。
mkdir -p "$MAIN/.cache"
PUBLOCK="$MAIN/.cache/publish.pid"
rm -f "$MAIN/.cache/publish.lock" 2>/dev/null || true
busy=""
if [[ -f "$PUBLOCK" ]]; then
  op="$(cat "$PUBLOCK" 2>/dev/null || true)"
  if [[ -n "$op" && "$op" != "$$" ]] && kill -0 "$op" 2>/dev/null && ps -p "$op" -o args= 2>/dev/null | grep -q "publish.sh"; then
    busy="publish.sh（PID $op）"
  fi
fi
orphan="$(pgrep -af 'tools/build.py' | grep -v "^$$ " | head -3 || true)"
[[ -z "$busy" && -n "$orphan" ]] && busy="build.py"
if [[ -n "$busy" ]]; then
  [[ $IFPENDING -eq 1 ]] && exit 0   # 自動取り込み：手動の publish が動いていれば今回は何もしない
  die "別の publish がまだ動いています（$busy）。終わるのを待つか、止めてからやり直してください。
  止める: pkill -f publish.sh; pkill -f tools/build.py
  ${orphan:+動いているもの:
$orphan}"
fi
echo $$ > "$PUBLOCK"
trap 'if [[ "$(cat "$PUBLOCK" 2>/dev/null)" == "$$" ]]; then rm -f "$PUBLOCK"; fi' EXIT
if [[ $IFPENDING -eq 1 ]]; then   # cron 用: 取り込み待ちの追加データ（または取り除き・移動の変更）がなければ何もしない
  n=$(.venv/bin/python - <<'PY'
import os, sys
sys.path.insert(0, "tools")
from remote import Remote
r = Remote(os.environ.get("WORKER_URL", ""), os.environ.get("WORKER_ADMIN_TOKEN", ""))
try:
    items = r.contrib_list()
except Exception:
    items = []
n = sum(1 for x in items if x.get("status") == "pending" or (x.get("status") == "removed" and (x.get("changed") or 0) > (x.get("built") or 0)))
n += 1 if r.get_cfg_json("refetch", []) else 0          # サイトで「取り直す」を予約したとき
q = r.get_cfg_json("qgen", {}) or {}
n += 1 if (q.get("at") or 0) > (r.get_cfg_json("qgen_built", 0) or 0) else 0   # 自動生成の設定を変えたとき
print(n)
PY
)
  w=$(.venv/bin/python tools/sheetwatch.py --check 2>/dev/null || echo 0)
  [[ "${n:-0}" -gt 0 || "${w:-0}" -gt 0 ]] || exit 0
  echo "取り込み待ちの追加データ ${n} 件／変更のあった監視スプレッドシート・設定 ${w} 件"
  IMPORTED+=("追加データ${n}件")
fi
sync_secrets
ensure_r2
maybe_redeploy_worker
T0=$SECONDS; sync_slides
# スライド参照（SLIDES_ROOT: Drive の一番上のフォルダ）とほかの資料群（RESOURCES: 家のサーバーなど）。
# 届かないときは前回取り込んだ分をそのまま使うので、publish は止めない
if [[ -n "${SLIDES_ROOT:-}${RESOURCES:-}" ]]; then
  ensure_venv
  PYTHONUNBUFFERED=1 .venv/bin/python tools/resources.py sync ${REFRESH_SLIDES:+--refresh} ${REFETCH_PATS:+--refetch "$REFETCH_PATS"} || c_warn "資料群の取得でエラーがありました（前回の分で続けます）"
fi
echo "⏱ 講義資料の同期 $((SECONDS-T0)) 秒"
BUILD_ARGS=()
[[ $NOAI -eq 1 ]] && BUILD_ARGS+=(--no-ai)
echo "ビルド中…"
site_sync
T0=$SECONDS; .venv/bin/python tools/build.py "${BUILD_ARGS[@]}"; echo "⏱ ビルド $((SECONDS-T0)) 秒"
touch docs/.nojekyll

if [[ $PREVIEW -eq 1 ]]; then
  c_ok "プレビュー: http://localhost:8000 （Ctrl+C で終了）"
  exec .venv/bin/python -m http.server 8000 -d docs
fi
[[ $NOPUSH -eq 1 ]] && { c_ok "ビルドのみ完了（push していません）"; exit 0; }

# ---------------------------------------------------------------- push
[[ -d .git ]] || die "git リポジトリではありません。./publish.sh --init を実行してください"
# 公開してはいけないもの（資料・ノート・キャッシュ・秘密情報）が .gitignore に無い／すでに追加済みでも、ここで直す
for ig in notes/ .cache/ .env .venv/ __pycache__/ '*.pyc' notes_extra/ slides/ worker/wrangler.toml worker/.dev.vars worker/.wrangler/ node_modules/ ai_memos/ contrib/ resources/; do
  grep -qxF "$ig" .gitignore 2>/dev/null || { echo "$ig" >> .gitignore; c_warn ".gitignore に $ig を追加しました"; }
done
# 送信前の未 push のコミットに、資料などが入っていたら、そのコミットをまとめ直す（作業フォルダの中身はそのまま）
git fetch -q origin main 2>/dev/null || true
if git rev-parse -q --verify origin/main >/dev/null 2>&1 && [[ -n "$(git rev-list origin/main..HEAD 2>/dev/null)" ]]; then
  if git -c core.quotepath=false diff --name-only origin/main HEAD | grep -qE '^(resources|slides|notes|notes_extra|contrib|ai_memos|\.cache)/'; then
    c_warn "未 push のコミットに資料などが入っていたので、まとめ直します"
    git reset -q --soft origin/main
  fi
fi
git rm -r -q --cached --ignore-unmatch resources slides notes notes_extra contrib ai_memos .cache >/dev/null 2>&1 || true
git add -A
# GitHub は 100MB を超えるファイルを受け付けない
big="$(git diff --cached --name-only -z | xargs -0 -I{} sh -c 'f="$1"; [ -f "$f" ] && [ "$(wc -c <"$f")" -gt 94371840 ] && echo "$f"' _ {} 2>/dev/null || true)"
if [[ -n "$big" ]]; then
  while IFS= read -r f; do git reset -q -- "$f"; c_warn "100MB を超えるので push から外しました: $f"; done <<<"$big"
fi
if git diff --cached --quiet; then
  c_ok "変更はありません"; exit 0
fi
msg="ノート更新"
[[ ${#IMPORTED[@]} -gt 0 ]] && msg+=": ${IMPORTED[*]}"
git commit -q -m "$msg ($(date +%F))"
check_remote
# github.com の IP を、いつもの名前解決 → DNS over HTTPS（1.1.1.1・8.8.8.8 に IP で直接）→ 前に引けた IP の順に探す。
# 公衆 Wi-Fi や Tailscale の DNS が github.com だけ引けないことがあるため（ほかのサイトは引ける）
gh_ip() {
  local ip="" j=""
  ip="$(getent ahostsv4 github.com 2>/dev/null | awk 'NR==1{print $1}' || true)"
  if [[ -z "$ip" ]]; then
    j="$(curl -fsS --max-time 6 -H 'accept: application/dns-json' 'https://1.1.1.1/dns-query?name=github.com&type=A' 2>/dev/null || true)"
    [[ -z "$j" ]] && j="$(curl -fsS --max-time 6 'https://8.8.8.8/resolve?name=github.com&type=A' 2>/dev/null || true)"
    [[ -n "$j" ]] && ip="$(python3 -c 'import json,sys;print(next((a["data"] for a in json.load(sys.stdin).get("Answer",[]) if a.get("type")==1),""))' <<<"$j" 2>/dev/null || true)"
  fi
  if [[ -n "$ip" ]]; then mkdir -p .cache; echo "$ip" > .cache/github_ip; else ip="$(cat .cache/github_ip 2>/dev/null || true)"; fi
  echo "$ip"
  return 0
}
push_pinned() {  # 名前解決を使わず、IP を指定して push する（https は curl の resolve、SSH は HostName）
  local ip="$1"
  if [[ "$(git remote get-url origin)" == https://* ]]; then
    timeout 300 git -c http.curloptResolve="github.com:443:$ip" push -q -u origin HEAD:main 2>&1
  else
    GIT_SSH_COMMAND="ssh -o ConnectTimeout=20 -o HostName=$ip -o HostKeyAlias=github.com" timeout 300 git push -q -u origin HEAD:main 2>&1
  fi
}
# 名前解決（DNS）の一時的な失敗などに備えて、少し待って何回かやり直す。https で届かないときは SSH を試す
pushed=0
for i in 1 2 3 4 5; do
  echo "push しています…（$i/5）"
  if out="$(timeout 300 git push -q -u origin HEAD:main 2>&1)"; then pushed=1; gh_ip >/dev/null || true; break; fi
  echo "$out" | tail -3
  if grep -q "Could not resolve host\|Could not resolve hostname" <<<"$out"; then
    ip="$(gh_ip)"
    if [[ -n "$ip" ]]; then
      c_warn "github.com の名前が引けないので、IP（$ip）を指定して送ります"
      if out="$(push_pinned "$ip")"; then pushed=1; break; fi
      echo "$out" | tail -3
    fi
  fi
  if grep -q "Could not resolve host\|Connection reset\|RPC failed\|timed out\|unable to access" <<<"$out"; then
    c_warn "push できませんでした（通信の問題）。$((i * 10)) 秒後にやり直します（$i/4）"
    [[ $i -lt 5 ]] && sleep $((i * 10)) && continue
  fi
  break
done
if [[ $pushed -ne 1 && "$(git remote get-url origin)" == https://* ]] && grep -q "Could not resolve host\|unable to access\|Connection reset\|RPC failed" <<<"$out"; then
  if ssh_ok; then
    c_warn "https では届かないので、SSH で送ります"
    if out="$(git push -q -u "$(remote_url ssh)" HEAD:main 2>&1)"; then
      pushed=1
      git remote set-url origin "$(remote_url ssh)"; git fetch -q origin 2>/dev/null || true
      git branch -q -u origin/main 2>/dev/null || true
      c_ok "送り先を SSH に切り替えました（https に戻すなら .env に GIT_REMOTE=https）"
    fi
  fi
fi
if [[ $pushed -ne 1 ]]; then
  echo "$out" | tail -3
  if grep -q "Could not resolve host" <<<"$out" && [[ "$(git remote get-url origin)" != https://* ]]; then
    c_warn "PC が github.com の名前を引けませんでした（DNS の一時的な不調。SSH の鍵の問題ではありません）。
  ping -c 2 github.com が通るのを確かめて、もう一度 ./publish.sh を実行してください。
  通らないときは: sudo systemctl restart systemd-resolved"
  elif grep -q "Could not resolve host\|unable to access" <<<"$out"; then
    c_warn "GitHub に https で届きません。SSH の鍵を登録すると、次から自動で SSH で送ります:
  ssh-keygen -t ed25519 -N \"\" -f ~/.ssh/id_medquiz && gh auth refresh -h github.com -s admin:public_key && gh ssh-key add ~/.ssh/id_medquiz.pub --title \"med-quiz \$(hostname)\"
  git config --local core.sshCommand \"ssh -i ~/.ssh/id_medquiz -o IdentitiesOnly=yes\""
  elif grep -q "Permission denied\|denied to deploy key\|not a valid repository" <<<"$out"; then
    c_warn "SSH の鍵か送り先が違います（git remote get-url origin と .env の GITHUB_REPO を確認）"
  fi
  die "push に失敗しました（コミットは手元に残っています。直したら ./publish.sh でそのまま送れます）"
fi
c_ok "push しました"
[[ -n "${GITHUB_REPO:-}" ]] && enable_pages

if command -v gh >/dev/null && [[ -n "${GITHUB_REPO:-}" ]]; then
  URL="$(timeout 20 gh api "repos/$GITHUB_REPO/pages" --jq .html_url 2>/dev/null || true)"
  [[ "$URL" =~ ^https?:// ]] || URL=""   # Pages がまだないと、gh はエラーの JSON を返すことがある
  if [[ -n "$URL" && -z "${SITE_URL:-}" ]]; then
    set_env SITE_URL "$URL"; site_register "$SITE_NAME" "" "$URL"
    c_warn "このサイトの URL を初めて登録しました。サイトの切り替えに出すには、このサイトと、ほかのサイトをもう一度ずつ publish してください（例: ./publish.sh --site ${SITE_NAME} と ./publish.sh）"
  fi
  if [[ $NOWAIT -eq 0 && -n "$URL" ]]; then
    sha="$(git rev-parse HEAD)"
    printf "Pages の反映を待っています"
    for _ in $(seq 1 60); do
      st="$(timeout 20 gh api "repos/$GITHUB_REPO/pages/builds/latest" --jq 'select(.commit=="'"$sha"'") | .status' 2>/dev/null || true)"
      [[ "$st" == "built" ]] && { echo; c_ok "反映完了: $URL"; exit 0; }
      [[ "$st" == "errored" ]] && { echo; die "Pages のビルドに失敗しました（GitHub の Actions / Pages 設定を確認）"; }
      printf "."; sleep 5
    done
    echo; c_warn "まだ反映中です。少し待ってから開いてください: $URL"
  else
    [[ -n "$URL" ]] && c_ok "サイト: $URL"
  fi
fi
