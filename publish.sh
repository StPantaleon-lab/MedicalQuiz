#!/usr/bin/env bash
# 学習ノートを ~/Downloads から取り込み → 問題データを作って暗号化 → GitHub に push（Pages に反映）
#
#   ./publish.sh 消化器 公衆衛生学        # 科目名（ファイル名の一部）で最新の xlsx を探す
#   ./publish.sh "消化器_学習ノート (3).xlsx"  # ファイル名・パス指定も可
#   ./publish.sh                         # 取り込みなしで再ビルドして push（設定変更後など）
#
# オプション:
#   --init      初回セットアップ（.env 作成・GitHub リポジトリ作成・Pages 有効化）
#   --no-ai     DeepSeek を呼ばない（キャッシュ済みの補修結果は使う）
#   -n, --no-push  ビルドだけして push しない
#   --preview   ビルド後にローカルでサイトを開く（http://localhost:8000）
#   --remove 科目  その科目をサイトから外す
#   --no-wait   push 後に Pages の反映完了を待たない
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

c_ok() { printf '\033[32m%s\033[0m\n' "$*"; }
c_warn() { printf '\033[33m%s\033[0m\n' "$*"; }
die() { printf '\033[31mエラー: %s\033[0m\n' "$*" >&2; exit 1; }

load_env() {
  if [[ -f .env ]]; then set -a; # shellcheck disable=SC1091
    . ./.env; set +a; fi
}

# ---------------------------------------------------------------- 引数
INIT=0 NOAI=0 NOPUSH=0 PREVIEW=0 NOWAIT=0
REMOVE=() ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --init) INIT=1 ;;
    --no-ai) NOAI=1 ;;
    -n|--no-push) NOPUSH=1 ;;
    --preview) PREVIEW=1; NOPUSH=1 ;;
    --no-wait) NOWAIT=1 ;;
    --remove) shift; REMOVE+=("${1:?--remove には科目名が必要です}") ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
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
    if gh repo view "$GITHUB_REPO" >/dev/null 2>&1; then
      git remote add origin "https://github.com/$GITHUB_REPO.git"
    else
      gh repo create "$GITHUB_REPO" --public --description "医学クイズ（問題データは暗号化済み）" >/dev/null
      git remote add origin "https://github.com/$GITHUB_REPO.git"
      c_ok "リポジトリ $GITHUB_REPO を作成しました"
    fi
  fi
}

enable_pages() {
  command -v gh >/dev/null || return 0
  if ! gh api "repos/$GITHUB_REPO/pages" >/dev/null 2>&1; then
    gh api -X POST "repos/$GITHUB_REPO/pages" -f "source[branch]=main" -f "source[path]=/docs" >/dev/null \
      && c_ok "GitHub Pages を有効にしました（main ブランチの /docs）" \
      || c_warn "Pages を自動で有効にできませんでした。Settings → Pages → Deploy from a branch → main /docs を選んでください"
  fi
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

# ================================================================= 本体
load_env
[[ $INIT -eq 1 ]] && do_init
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

ensure_venv
BUILD_ARGS=()
[[ $NOAI -eq 1 ]] && BUILD_ARGS+=(--no-ai)
echo "ビルド中…"
.venv/bin/python tools/build.py "${BUILD_ARGS[@]}"
touch docs/.nojekyll

if [[ $PREVIEW -eq 1 ]]; then
  c_ok "プレビュー: http://localhost:8000 （Ctrl+C で終了）"
  exec .venv/bin/python -m http.server 8000 -d docs
fi
[[ $NOPUSH -eq 1 ]] && { c_ok "ビルドのみ完了（push していません）"; exit 0; }

# ---------------------------------------------------------------- push
[[ -d .git ]] || die "git リポジトリではありません。./publish.sh --init を実行してください"
git add -A
if git diff --cached --quiet; then
  c_ok "変更はありません"; exit 0
fi
msg="ノート更新"
[[ ${#IMPORTED[@]} -gt 0 ]] && msg+=": ${IMPORTED[*]}"
git commit -q -m "$msg ($(date +%F))"
git push -q -u origin HEAD:main
c_ok "push しました"
[[ -n "${GITHUB_REPO:-}" ]] && enable_pages

if command -v gh >/dev/null && [[ -n "${GITHUB_REPO:-}" ]]; then
  URL="$(gh api "repos/$GITHUB_REPO/pages" --jq .html_url 2>/dev/null || true)"
  if [[ $NOWAIT -eq 0 && -n "$URL" ]]; then
    sha="$(git rev-parse HEAD)"
    printf "Pages の反映を待っています"
    for _ in $(seq 1 60); do
      st="$(gh api "repos/$GITHUB_REPO/pages/builds/latest" --jq 'select(.commit=="'"$sha"'") | .status' 2>/dev/null || true)"
      [[ "$st" == "built" ]] && { echo; c_ok "反映完了: $URL"; exit 0; }
      [[ "$st" == "errored" ]] && { echo; die "Pages のビルドに失敗しました（GitHub の Actions / Pages 設定を確認）"; }
      printf "."; sleep 5
    done
    echo; c_warn "まだ反映中です。少し待ってから開いてください: $URL"
  else
    [[ -n "$URL" ]] && c_ok "サイト: $URL"
  fi
fi
