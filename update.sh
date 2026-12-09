#!/bin/bash
# auto-update: git pull --rebase + docker rebuild on source change
set -e

# ── 동시 실행 방지 (빌드가 1분 이상 걸릴 때 cron 중복 실행 차단) ────────────────
exec 9>/tmp/update_stock.lock
flock -n 9 || { echo "[update] already running, skipping"; exit 0; }

cd /home/inwhan/stock-bot

# ── 묵은 index.lock 정리 ──────────────────────────────────────────────
# git 이 중간에 죽으면(전원·OOM) .git/index.lock 이 남아 이후 모든 git add/rebase 가 실패한다.
# 2026-09-30~10-02: 이 상태로 백업 push 와 자동 배포가 사흘간 멈췄다.
# 10분 넘게 된 잠금이고 git 프로세스가 하나도 없을 때만 지운다(진행 중인 git 은 건드리지 않음).
if [ -f .git/index.lock ] && ! pgrep -x git >/dev/null 2>&1 && [ -n "$(find .git/index.lock -mmin +10 2>/dev/null)" ]; then
  echo "[update] 묵은 .git/index.lock 제거"
  rm -f .git/index.lock
fi

# ── SQLite WAL 사이드카(-wal/-shm/-journal)는 git 이 건드리지 않게 ──────────────
# 백업이 data/swing.db-wal·-shm 을 커밋해 버려 추적 파일이 됐고, 매분 rebase --autostash 가
# 이 파일들을 stash→재적용(새 inode 로 교체)했다. 스윙봇이 DB 를 열고 있는 장중에 이게 일어나면
# 봇은 옛 inode 에 계속 쓰고 웹은 git 스냅샷을 읽어 "database disk image is malformed"·
# 보유 종목 수 미갱신이 났다(2026-10-06). skip-worktree 로 stash·reset 대상에서 뺀다.
# (.gitignore 에도 추가했으므로 다음 백업 때 추적 해제되면 이 루프는 자연히 할 일이 없어진다.)
# 실전 시세 런타임 파일(data/.kis_quote_*)도 같은 이유로 제외 — 12/09 autostash 충돌로 웹 상한 18이
# git 값 3으로 되돌아갔다. .gitignore 에 넣었으니 다음 자정 백업이 추적 해제한다.
for f in $(git ls-files -- 'data/*.db-wal' 'data/*.db-shm' 'data/*.db-journal' 'data/.kis_quote_*'); do
  git update-index --skip-worktree -- "$f" 2>/dev/null || true
done

# ── .env.overrides: origin/main 이 진실의 원천 ──────────────────────────────
# PC(또는 Claude)가 git에 push한 값이 정본. 과거에는 파일을 mv 후 rebase 했는데,
# autostash 가 "추적파일 삭제"를 stash→재적용하면서 .env.overrides 가 사라지고
# stash 가 무한 누적되는 버그가 있었음(매분 크론에서 매번 파일 증발).
# → mv 방식 폐기. fetch 후 origin 버전으로 작업트리를 동기화해 rebase 충돌을 없애고,
#   rebase 뒤 다시 origin 버전을 강제 적용(자가복구)한다.
_OVR=".env.overrides"

# 이전 버전의 잔여 백업 정리
[ -f "${_OVR}.rebase_bak" ] && rm -f "${_OVR}.rebase_bak"

# origin 버전을 .env.overrides 에 반영하는 헬퍼 — 반드시 "제자리 쓰기"(같은 inode).
#   - 예전엔 temp 에 쓰고 mv 로 교체했는데, 도커 단일 파일 바인드마운트는 inode 를 고정하므로
#     mv 순간 떠 있던 컨테이너(stock-bot·stock-web·leader-bot)는 옛 파일(고아 inode)을 계속 봤다.
#     → 웹에서 저장한 값은 고아 파일에만 쓰여 대시보드·단타봇엔 보이지만 호스트 파일엔 없고,
#       매일 run --rm 으로 새로 뜨는 swing-bot 만 호스트 파일을 읽어 다른 값으로 돌았다
#       (2026-09-19: 슬롯 10 저장 → 스윙은 5슬롯 1,000만 진입).
#   - `>` 는 같은 inode 를 truncate 후 채우므로 컨테이너도 즉시 같은 내용을 본다. 그 찰나의
#     0바이트 파일은 봇 쪽 _reload_env_if_changed 가 "빈 overrides 는 건너뜀" 으로 막는다.
#   - 내용이 동일하면 아예 건드리지 않아 mtime 변화도, 불필요한 reload 도 없음.
# 파이 로컬 키 — 스크리너(stock-web)가 매일 파이에서 직접 쓰는 값(SYMBOLS, SCREENER_SECTOR).
#   이 둘까지 origin 으로 덮으면 스크리너가 고른 종목이 1분 안에 git 값으로 되돌아간다
#   (2026-10-02 확인: 10/1·10/2 선별이 전부 034020,241560,123330 으로 복귀).
#   스크립트 시작 시점 값을 변수로 잡아 두고, 동기화 때마다 origin 내용에 그 줄만 끼워 넣는다.
#   rebase/self-heal 의 reset 이 파일을 갈아엎어도 변수에서 복원된다. 나머지 키는 여전히 git 이 정본.
_LOCAL_KEYS="SYMBOLS SCREENER_SECTOR"
declare -A _LOCAL_VAL
for _k in $_LOCAL_KEYS; do
  _LOCAL_VAL[$_k]=$(grep -m1 "^${_k}=" "$_OVR" 2>/dev/null || true)
done

_apply_local_keys() {   # $1 = origin 내용이 담긴 임시 파일
  local k line
  for k in $_LOCAL_KEYS; do
    line="${_LOCAL_VAL[$k]}"
    [ -n "$line" ] || continue
    if grep -q "^${k}=" "$1"; then
      LINE="$line" awk -v k="$k" 'index($0, k "=") == 1 { print ENVIRON["LINE"]; next } { print }' "$1" > "$1.k" && cat "$1.k" > "$1"
      rm -f "$1.k"
    else
      printf '%s\n' "$line" >> "$1"
    fi
  done
}

# 웹 저장 키 — 웹(파라미터 탭)에서 저장한 값은 stock-web 이 data/coord/web_overrides.env 에 남긴다.
#   예전엔 아래 동기화가 이것까지 origin 값으로 덮어 웹 저장이 1분 안에 되돌아갔다
#   (2026-12-03 08:54 대장주 매매 OFF 저장 → 08:55 ON 복귀). 이제 origin 위에 웹 값을 다시 얹는다.
#   단, 직전 동기화 이후 origin 에서 그 키 값이 바뀌었으면(PC 에서 새로 push) git 이 더 새 값이므로
#   웹 기록에서 그 키를 지운다. 비교 기준은 직전 origin 스냅샷(overrides_origin_last.env).
_WEB_OVR="data/coord/web_overrides.env"
_ORIG_LAST="data/coord/overrides_origin_last.env"
_prune_web_keys() {   # $1 = 새 origin 내용(로컬 키 끼우기 전)
  [ -s "$_WEB_OVR" ] && [ -s "$_ORIG_LAST" ] || return 0
  local out="${_WEB_OVR}.p.$$"
  if awk 'FNR==1 { f++ }
    f==1 { i=index($0,"="); if (i>1 && $0 !~ /^#/) last[substr($0,1,i-1)]=substr($0,i+1); next }
    f==2 { i=index($0,"="); if (i>1 && $0 !~ /^#/) now[substr($0,1,i-1)]=substr($0,i+1); next }
    { i=index($0,"="); if (i<2) next; k=substr($0,1,i-1)
      if ((k in last) != (k in now)) next
      if ((k in now) && last[k] != now[k]) next
      print }' "$_ORIG_LAST" "$1" "$_WEB_OVR" > "$out" 2>/dev/null; then
    if ! cmp -s "$out" "$_WEB_OVR"; then
      echo "[update] origin 에서 바뀐 키는 웹 저장 기록에서 해제"
      cat "$out" > "$_WEB_OVR"
    fi
  fi
  rm -f "$out"
}
_apply_web_keys() {   # $1 = origin 내용이 담긴 임시 파일
  [ -s "$_WEB_OVR" ] || return 0
  local line k
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    k="${line%%=*}"
    [ -n "$k" ] && [ "$k" != "$line" ] || continue
    case "$k" in *[!A-Za-z0-9_]*) continue ;; esac
    if grep -q "^${k}=" "$1"; then
      LINE="$line" awk -v k="$k" 'index($0, k "=") == 1 { print ENVIRON["LINE"]; next } { print }' "$1" > "$1.k" && cat "$1.k" > "$1"
      rm -f "$1.k"
    else
      printf '%s\n' "$line" >> "$1"
    fi
  done < "$_WEB_OVR"
}
_sync_overrides() {
  local tmp="${_OVR}.tmp.$$"
  if git cat-file -p origin/main:"$_OVR" > "$tmp" 2>/dev/null && [ -s "$tmp" ]; then
    mkdir -p data/coord
    _prune_web_keys "$tmp" || true
    cp "$tmp" "$_ORIG_LAST" 2>/dev/null || true
    _apply_local_keys "$tmp"
    _apply_web_keys "$tmp" || true
    if ! cmp -s "$tmp" "$_OVR"; then
      cat "$tmp" > "$_OVR"
    fi
    rm -f "$tmp"
  else
    rm -f "$tmp"   # origin에 파일이 없거나 빈 경우 기존 파일 보존
  fi
}

# ── git pull --rebase ────────────────────────────────────────────────────────
BEFORE=$(git rev-parse HEAD)

git fetch origin main

# .env.overrides 는 항상 skip-worktree — 안 걸려 있으면 SYMBOLS 가 origin 과 다를 때마다
#   rebase --autostash 가 stash/pop 으로 파일을 새 inode 로 갈아끼운다. 떠 있는 컨테이너는 옛 inode(고아)에
#   붙어 있어 스크리너가 02:00 에 쓴 SYMBOLS 가 호스트 파일엔 안 남고, 다음 재기동 때 git 값으로 복귀했다
#   (2026-10-06: 332570,290550 → 재기동 후 034020,241560,123330). 예전엔 backup.py 만 걸었고
#   self-heal 이 풀면 다시 걸 주체가 없었다 → 매회 건다.
git update-index --skip-worktree -- "$_OVR" 2>/dev/null || true

# rebase 전: .env.overrides 를 origin 버전으로 맞춰 stash/충돌 원천 차단
_sync_overrides
# git add 하지 않는다 — 이제 SYMBOLS·SCREENER_SECTOR 만큼 origin 과 다를 수 있어, 스테이징하면
# backup.py 의 git commit 에 같이 실려 origin 으로 올라간다. 미스테이징 차이는 autostash 가 처리하고,
# 충돌로 stash 가 남더라도 rebase 뒤 _sync_overrides 가 변수에서 다시 끼워 넣는다.
git reset -q -- "$_OVR" 2>/dev/null || true

git rebase --autostash origin/main || {
  # ── self-heal: rebase 실패 = diverge 굳음 → origin/main 으로 강제 정렬 ──────
  # 파이 working tree에 코드 파일이 modified로 남으면("Entry not uptodate" 등)
  # rebase가 막혀 1 vs N diverge가 영구화된다. 이때 origin이 코드의 정본이므로
  # 강제 reset 으로 자가복구한다. 미push 커밋(자정 data 백업 등)은 _selfheal_bak
  # 브랜치 + reflog 에 남아 사후 복구가 가능하다.
  echo "[update] rebase 실패 — self-heal로 origin/main 강제 정렬"
  git rebase --abort 2>/dev/null || true
  git branch -f _selfheal_bak HEAD 2>/dev/null || true   # 미push 커밋 안전망
  # backup.py가 건 skip-worktree 때문에 reset이 막히지 않도록 해제
  git update-index --no-skip-worktree "$_OVR" 2>/dev/null || true
  if ! git reset --hard origin/main; then
    echo "[update] self-heal reset 실패, 종료"
    _sync_overrides
    exit 1
  fi
  _sync_overrides   # .env.overrides 를 origin(정본) 값으로 복원
  git update-index --skip-worktree -- "$_OVR" 2>/dev/null || true   # 위에서 푼 것 복구
  echo "[update] self-heal 완료 → origin/main 정렬 (직전 상태: _selfheal_bak)"
}

AFTER=$(git rev-parse HEAD)

# rebase 성공: origin 버전 강제 적용(자가복구) — 파일이 비었거나 사라져도 복원됨
_sync_overrides
echo "[update] .env.overrides origin 버전 동기화 완료"

# ── caddy 폐지(2026-07-16) 잔재 제거 ──────────────────────────────────────────
# 웹 자체 로그인으로 대체 — 캐디 컨테이너가 남아있으면 stock-web 의 8001
# 바인딩과 충돌해 웹이 못 뜨므로, 스킵 경로보다 먼저 매회 확인해 제거한다.
if docker ps -a --format '{{.Names}}' | grep -qx caddy; then
  echo "[update] removing retired caddy container"
  docker rm -f caddy 2>/dev/null || true
  # 구버전 스크립트가 이미 8001 충돌로 웹을 못 띄웠을 수 있음 → 즉시 재기동
  docker compose up -d stock-web 2>/dev/null || true
fi

mkdir -p data   # 해시 파일 저장 디렉터리 보장

# ── 의존성 변경 감지 (커밋 여부와 무관하게 항상 체크) ──────────────────────────
# requirements.txt + Dockerfile 내용 해시를 마지막 빌드 시점과 비교.
# 수동 git pull 후 update.sh가 "no new commits"로 스킵해도 재빌드가 보장됨.
_HASH_FILE="data/.last_build_hash"
# 패키지 이름만 추출 (버전 제거) + Dockerfile → 새 패키지 추가·삭제·Dockerfile 변경 시만 재빌드
_CUR_HASH=$(grep -v '^\s*#' requirements.txt 2>/dev/null | sed 's/[><=!].*//' | tr -d ' ' | sort | cat - Dockerfile 2>/dev/null | md5sum | cut -d' ' -f1)
_PREV_HASH=$(cat "$_HASH_FILE" 2>/dev/null || echo "")
_NEED_BUILD=false
if [ "$_CUR_HASH" != "$_PREV_HASH" ]; then
  echo "[update] requirements/Dockerfile changed — will rebuild"
  _NEED_BUILD=true
fi

# ── 새 커밋 없고 재빌드도 불필요하면 스킵 ──────────────────────────────────────
if [ "$BEFORE" = "$AFTER" ] && [ "$_NEED_BUILD" = "false" ]; then
  echo "[update] no new commits, skipping docker restart"
  exit 0
fi

[ "$BEFORE" != "$AFTER" ] && echo "[update] new commits: $BEFORE → $AFTER"

CHANGED=$(git diff --name-only "$BEFORE" "$AFTER" 2>/dev/null || echo "")

# ── data/ 백업 커밋뿐이면 재시작 생략 ──────────────────────────────────────────
# 자정 백업(trades/reviews/news 등 data/ 만 커밋)이 매일 봇을 재시작시키는 문제 방지.
# 코드·설정 파일이 하나라도 섞여 있으면 정상 재시작 경로로 진행.
if [ "$_NEED_BUILD" = "false" ] && [ -n "$CHANGED" ] \
   && ! echo "$CHANGED" | grep -qv '^data/'; then
  echo "[update] data/ backup commits only — skipping docker restart"
  exit 0
fi

# ── docker 재시작 ────────────────────────────────────────────────────────────
docker compose stop stock-bot stock-web leader-bot 2>/dev/null || true
docker compose rm -f stock-bot stock-web leader-bot 2>/dev/null || true
if [ "$_NEED_BUILD" = "true" ] || echo "$CHANGED" | grep -qE '^(requirements\.txt|Dockerfile)'; then
  echo "[update] rebuilding image..."
  # 빌드 시작 전에 해시 저장 (cron 재진입 방지 — 빌드가 1분 이상 걸릴 수 있음)
  echo "$_CUR_HASH" > "$_HASH_FILE"
  docker compose up -d --build stock-bot stock-web leader-bot
  # 스윙봇: 상시 컨테이너가 아니라 크론이 `run --rm` 으로 매번 새로 띄우는 profile 서비스.
  # 코드·.env.overrides 는 볼륨 마운트라 다음 실행에 자동 반영되지만, 이미지는 서비스별로
  # 따로 만들어지므로 requirements/Dockerfile 이 바뀌면 여기서 같이 빌드해 둔다.
  # (build 는 실행 중인 swing-bot-run 컨테이너를 건드리지 않음 — 장중 live 안전)
  echo "[update] rebuilding swing-bot image..."
  docker compose build swing-bot || echo "[update] swing-bot build 실패 (다음 크론에 재시도)"
else
  echo "[update] code/config changed — restarting"
  docker compose up -d stock-bot stock-web leader-bot
  # swing-bot 은 재시작 대상 아님: 볼륨 마운트라 다음 크론 실행부터 새 코드 사용,
  # 장중 실행 중인 live 프로세스를 끊지 않는다.
fi
