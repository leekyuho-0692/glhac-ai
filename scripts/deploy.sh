#!/usr/bin/env bash
# GL-HAC AI v3 — 배포
#
# 지금까지 손으로 하던 것(백업 → rsync → 소유권 → 재기동 → 확인)을 한 줄로 묶는다.
# 손으로 하면 매번 빠뜨리는 게 생긴다 — 실제로 겪은 것들:
#   · chown 을 root 로 해서 서비스가 못 읽고 죽었다(서비스는 rocky 로 돈다)
#   · SELinux 라벨(restorecon)을 안 해서 nginx 가 403 을 냈다
#   · 번들 파일명을 그대로 둔 채 내용만 바꿔 캐시가 옛 파일을 계속 줬다
#
# 핵심 규칙 — **실패하면 되돌린다.** 배포 후 헬스체크가 통과해야 끝난 것으로 본다.
#
# 사용:
#   bash scripts/deploy.sh                 # 코드+레포 homepage/ 배포
#   bash scripts/deploy.sh --app-only      # 코드만
#   bash scripts/deploy.sh --home-only     # 레포 homepage/만 (기본 원본)
#   bash scripts/deploy.sh --dry-run       # 뭘 보낼지만 보여 준다
#   bash scripts/deploy.sh --rollback      # 직전 백업으로 되돌린다
#   bash scripts/deploy.sh --check-deps    # (선택) requirements.lock 과 운영 venv 차이를 경고만 한다(배포는 그대로)
# 보관: health 200 배포 성공 후 종류별 최신 GLHAC_DEPLOY_KEEP개(기본 5, 1~50) 유지 + 이번 TS 보호; 실패·rollback은 정리하지 않는다.
#
# 환경변수(없으면 아래 기본값):
#   GLHAC_SSH_KEY  GLHAC_SSH_HOST  GLHAC_HOME_SRC  GLHAC_DEPLOY_KEEP
#   GLHAC_HOME_SRC: 스크립트가 있는 레포의 homepage/ 절대경로 (실행 위치와 무관)
#   레포 homepage/ 배포 전 git fetch origin 후 origin/main 일치 및 미커밋·미추적 변경 없음을 확인.
#   GLHAC_HOME_ALLOW_DIFF=1: 위 일치 검사를 건너뛰고 강제 배포 (--app-only/--rollback은 검사 안 함)
set -euo pipefail

if [ -n "${GLHAC_SSH_KEY:-}" ]; then
  KEY="$GLHAC_SSH_KEY"
elif [ -f "$HOME/.ssh/glhac_prod.pem" ]; then
  KEY="$HOME/.ssh/glhac_prod.pem"
elif [ -f "$HOME/.ssh/glhac_prod_backup.pem" ]; then
  KEY="$HOME/.ssh/glhac_prod_backup.pem"
else
  KEY="$HOME/Downloads/SSH_KeyPair-260908134815.pem"
fi
HOST="${GLHAC_SSH_HOST:-rocky@1.201.116.174}"
APP_SRC="$(cd "$(dirname "$0")/.." && pwd)"
HOME_SRC="${GLHAC_HOME_SRC:-$APP_SRC/homepage}"

REMOTE_APP=/opt/glhac/app
REMOTE_HOME=/var/www/glhac-home
SVC=glhac-app
OWNER=rocky:rocky            # 서비스 실행 계정 — root 로 바꾸면 앱이 못 읽는다
HEALTH=http://127.0.0.1:8800/health

DO_APP=1; DO_HOME=1; DRY=0; ROLLBACK=0; CHECK_DEPS=0
for a in "$@"; do
  case "$a" in
    --app-only)  DO_HOME=0 ;;
    --home-only) DO_APP=0 ;;
    --dry-run)   DRY=1 ;;
    --rollback)  ROLLBACK=1 ;;
    --check-deps) CHECK_DEPS=1 ;;
    -h|--help)   sed -n '2,/^set -euo pipefail/{ /^#/p; }' "$0"; exit 0 ;;
    *) echo "모르는 옵션: $a"; exit 2 ;;
  esac
done

HOST_CHECK="${GLHAC_SSH_HOST_CHECK:-accept-new}"
SSH=(ssh -i "$KEY" -o "StrictHostKeyChecking=$HOST_CHECK" "$HOST")
RSYNC_SSH="ssh -i $KEY -o StrictHostKeyChecking=$HOST_CHECK"
TS="$(date +%Y%m%d%H%M%S)"
say() { printf '  %s\n' "$*"; }
case "$KEY" in
  "$HOME/Downloads/"*) say "경고: SSH 키가 Downloads 폴더에 있습니다 (~/.ssh/glhac_prod.pem 이전 권장)" ;;
esac

# ── 홈페이지 원본 점검 — 의존성 점검을 포함한 모든 원격 접근보다 먼저 ──────────
if [ "$DO_HOME" = 1 ] && [ "$ROLLBACK" = 0 ]; then
  [ -d "$HOME_SRC" ] || { echo "홈페이지 소스가 없습니다: $HOME_SRC"; exit 1; }
  # 같은 디렉터리를 가리키는 상대경로·심볼릭 링크·끝의 /도 검사한다.
  if [ "$HOME_SRC" -ef "$APP_SRC/homepage" ]; then
    if [ "${GLHAC_HOME_ALLOW_DIFF:-0}" = 1 ]; then
      say "경고: GLHAC_HOME_ALLOW_DIFF=1 — 레포 homepage/ origin/main 일치 검사를 건너뜁니다"
    else
      say "레포 homepage/ 확인: $HOME_SRC (origin/main 및 작업 트리)"
      if ! git -C "$APP_SRC" fetch origin; then
        echo "git fetch origin 실패: 레포 homepage/ 최신 상태를 확인할 수 없어 홈페이지 배포를 중단합니다"
        exit 1
      fi
      if ! git -C "$APP_SRC" diff --quiet origin/main -- homepage \
        || ! HOME_STATUS="$(git -C "$APP_SRC" status --porcelain --untracked-files=all -- homepage)" \
        || [ -n "$HOME_STATUS" ]; then
        echo "레포 homepage/ 가 origin/main 과 다릅니다(오래된 브랜치이거나 미커밋 변경). 홈페이지 배포를 중단합니다"
        exit 1
      fi
    fi
  fi
fi

# ── (선택) 의존성 점검 — 경고만, 배포 흐름·종료코드에 영향 없음 ──────────────────
if [ "$CHECK_DEPS" = 1 ]; then
  LOCK="$APP_SRC/requirements.lock"
  if [ ! -f "$LOCK" ]; then
    say "경고: requirements.lock 이 없어 의존성 점검을 건너뜁니다"
  elif ! RFREEZE="$("${SSH[@]}" /opt/glhac/.venv/bin/pip freeze 2>/dev/null)" || [ -z "$RFREEZE" ]; then
    say "경고: 운영 venv 의 pip freeze 를 읽지 못했습니다 — 의존성 점검을 건너뜁니다"
  else
    DEPDIFF="$(diff <(grep -vE '^[[:space:]]*(#|$)' "$LOCK" | sort -f) <(printf '%s\n' "$RFREEZE" | sort -f) || true)"
    if [ -n "$DEPDIFF" ]; then
      say "경고: requirements.lock 과 운영 venv 가 다릅니다( < lock / > 운영 ) — 배포는 계속합니다"
      printf '%s\n' "$DEPDIFF" | sed 's/^/    /'
    else
      say "의존성: requirements.lock 과 운영 venv 일치"
    fi
  fi
fi

# ── 되돌리기 ──────────────────────────────────────────────────────────────
if [ "$ROLLBACK" = 1 ]; then
  say "직전 백업으로 되돌립니다"
  "${SSH[@]}" bash -se <<'EOS'
set -euo pipefail
LAST=$(ls -t /opt/glhac-app-bak-*.tgz 2>/dev/null | head -1)
[ -n "$LAST" ] || { echo "  되돌릴 백업이 없습니다"; exit 1; }
echo "  사용할 백업: $LAST"
sudo tar xzf "$LAST" -C /opt/glhac
sudo chown -R rocky:rocky /opt/glhac/app
sudo systemctl restart glhac-app
sleep 8
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8800/health || echo 000)
echo "  health: $code"
[ "$code" = "200" ] || exit 1
EOS
  say "되돌리기 완료"
  exit 0
fi

# ── 사전 점검 ─────────────────────────────────────────────────────────────
[ -f "$KEY" ] || { echo "SSH 키가 없습니다: $KEY"; exit 1; }

say "대상 $HOST"
say "코드 $([ $DO_APP = 1 ] && echo "$APP_SRC/app → $REMOTE_APP" || echo '(건너뜀)')"
say "홈페이지 원본 (기본: 레포 homepage/) $([ $DO_HOME = 1 ] && echo "$HOME_SRC → $REMOTE_HOME" || echo '(건너뜀)')"

# 보낼 것이 뭔지 먼저 보여 준다(--dry-run 이면 여기서 끝)
RS_EXCL=(--exclude '__pycache__' --exclude '*.bak-*' --exclude '*.pyc'
         --exclude '.DS_Store' --exclude '*.db' --exclude '*.db-*')
if [ "$DO_APP" = 1 ]; then
  say "── 코드 변경분 ──"
  rsync -azc --dry-run --itemize-changes -e "$RSYNC_SSH" \
    "${RS_EXCL[@]}" "$APP_SRC/app/" "$HOST:$REMOTE_APP/" 2>/dev/null \
    | grep -vE '^\.d|^$' | head -30 || true
fi
if [ "$DRY" = 1 ]; then say "dry-run — 아무것도 바꾸지 않았습니다"; exit 0; fi

# ── 배포 버전 정보 생성 ────────────────────────────────────────────────────
# app/VERSION 한 줄("<해시>[-dirty] <시각>")을 만들어 코드와 함께 보낸다. /health 의 build 로 노출된다.
# (app/VERSION 은 .gitignore 라 이 파일 때문에 -dirty 가 되지는 않는다. 코드 배포를 건너뛰면 빈 값.)
BUILD_ID=""
if [ "$DO_APP" = 1 ]; then
  GIT_HASH=$(cd "$APP_SRC" && git rev-parse --short HEAD 2>/dev/null || echo "unknown")
  GIT_DIRTY=""
  if [ -n "$(cd "$APP_SRC" && git status --porcelain 2>/dev/null)" ]; then GIT_DIRTY="-dirty"; fi
  BUILD_ID="$GIT_HASH$GIT_DIRTY $(date '+%Y-%m-%d %H:%M:%S %Z')"
  printf '%s\n' "$BUILD_ID" > "$APP_SRC/app/VERSION"
  say "버전 파일 생성: $BUILD_ID"
fi

# Stop if an operator changed previously deployed files directly on the server.
"${SSH[@]}" bash -se <<'EOS'
set -euo pipefail
if [ -f /opt/glhac/.app-deploy-checksums ]; then
  cd /opt/glhac/app
  if ! sha256sum --quiet -c /opt/glhac/.app-deploy-checksums; then
    echo '서버에 미반영 소스 변경이 있습니다. 운영본을 먼저 보존·병합하세요.' >&2
    exit 1
  fi
fi
EOS

# ── 백업 ──────────────────────────────────────────────────────────────────
say "백업 중"
"${SSH[@]}" bash -se <<EOS
set -euo pipefail
DBOWN=\$(stat -c %U /var/lib/glhac/glhac_v3.db)
sudo -u "\$DBOWN" /opt/glhac/.venv/bin/python << 'PYEOF'
import sqlite3
db_path = "/var/lib/glhac/glhac_v3.db"
backup_path = "/var/lib/glhac/glhac_v3.db.bak-deploy-$TS"
conn = sqlite3.connect("file:/var/lib/glhac/glhac_v3.db?mode=ro", uri=True)
backup_conn = sqlite3.connect(backup_path)
conn.backup(backup_conn)
backup_conn.close()
conn.close()
print(f"DB 백업 완료: {backup_path}")
PYEOF
result=\$(sudo -u "\$DBOWN" sqlite3 /var/lib/glhac/glhac_v3.db.bak-deploy-$TS "PRAGMA integrity_check")
if [ "\$result" != "ok" ]; then
  echo "❌ 백업 무결성 검사 실패: \$result"
  exit 1
fi
sudo tar czf /opt/glhac-app-bak-$TS.tgz -C /opt/glhac app
sudo tar czf /opt/glhac-home-bak-$TS.tgz -C /var/www glhac-home
# 배포 성공을 확인한 뒤에만 오래된 배포 백업을 정리한다.
EOS

# ── 전송 ──────────────────────────────────────────────────────────────────
if [ "$DO_APP" = 1 ]; then
  say "코드 전송"
  rsync -az --delete -e "$RSYNC_SSH" "${RS_EXCL[@]}" \
    "$APP_SRC/app/" "$HOST:/tmp/dep-app-$TS/"
fi
if [ "$DO_HOME" = 1 ]; then
  say "홈페이지 전송: $HOME_SRC"
  rsync -az -e "$RSYNC_SSH" \
    --exclude 'tools/' --exclude 'tests/' --exclude 'docs/' --exclude 'README*' \
    --exclude '.gitignore' --exclude '*.py' --exclude '*.md' \
    --exclude '.DS_Store' --exclude '__pycache__' \
    "$HOME_SRC/" "$HOST:/tmp/dep-home-$TS/"
fi

# ── 적용 · 확인 · 실패 시 되돌리기 ────────────────────────────────────────
say "적용 후 확인"
"${SSH[@]}" bash -se <<EOS
set -uo pipefail
APPLIED=0
if [ -d /tmp/dep-app-$TS ]; then
  sudo rsync -ac /tmp/dep-app-$TS/ $REMOTE_APP/
  sudo chown -R $OWNER $REMOTE_APP          # root 로 두면 서비스가 못 읽는다
  APPLIED=1
fi
if [ -d /tmp/dep-home-$TS ]; then
  sudo rsync -a /tmp/dep-home-$TS/ $REMOTE_HOME/
  sudo chown -R $OWNER $REMOTE_HOME
  sudo restorecon -R $REMOTE_HOME 2>/dev/null   # SELinux 라벨 — 없으면 nginx 가 403
fi
rm -rf /tmp/dep-app-$TS /tmp/dep-home-$TS

if [ "\$APPLIED" = 1 ]; then
  sudo systemctl restart $SVC
  ok=0
  for i in \$(seq 1 30); do
    code=\$(curl -s -o /dev/null -w '%{http_code}' $HEALTH || echo 000)
    if [ "\$code" = "200" ]; then ok=1; echo "  health 200 (\${i}s)"; break; fi
    sleep 1
  done
  if [ "\$ok" != 1 ]; then
    echo "  ❌ 기동 실패 — 되돌립니다"
    sudo journalctl -u $SVC -n 20 --no-pager | tail -12
    sudo tar xzf /opt/glhac-app-bak-$TS.tgz -C /opt/glhac
    sudo chown -R $OWNER $REMOTE_APP
    sudo systemctl restart $SVC; sleep 8
    echo "  되돌린 뒤 health: \$(curl -s -o /dev/null -w '%{http_code}' $HEALTH)"
    exit 1
  fi
  (cd $REMOTE_APP && find . -type f ! -path '*/__pycache__/*' ! -name '*.pyc' ! -name '*.bak-*' ! -name '*.db*' ! -name '.DS_Store' -print0 | sort -z | xargs -0 sha256sum) | sudo tee /opt/glhac/.app-deploy-checksums >/dev/null
  sudo chmod 644 /opt/glhac/.app-deploy-checksums
else
  # 홈페이지만 배포해도 health 200을 확인해야 백업 정리를 허용한다.
  code=\$(curl -s -o /dev/null -w '%{http_code}' $HEALTH || echo 000)
  echo "  health: \$code"
  [ "\$code" = "200" ] || exit 1
fi
echo "  ui:   \$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8800/ui/)"

# 배포된 버전 확인 — 방금 보낸 VERSION 과 /health 의 build 가 같아야 새 코드가 떠 있는 것이다.
# (BUILD_ID 는 로컬에서 확장돼 따옴표 안에 들어가고, \$ 로 쓴 것은 원격에서 확장된다)
if [ "\$APPLIED" = 1 ]; then
  expected_build='$BUILD_ID'
  remote_build=\$(curl -s $HEALTH 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin).get('build','unknown'))" 2>/dev/null || echo "unknown")
  echo "  build: \$remote_build"
  if [ "\$remote_build" != "\$expected_build" ]; then
    echo "  ⚠️  build 불일치 — 기대: \$expected_build / 실제: \$remote_build (옛 프로세스가 떠 있거나 VERSION 이 전송되지 않았을 수 있음)"
  fi
fi
EOS

# ── 바깥에서 실제로 열리는지 ──────────────────────────────────────────────
say "── 공개 확인 ──"
for u in https://glhac.co.kr/ui/ https://glhac.com/ https://glhac.com/board/; do
  say "$u → $(curl -s -o /dev/null -w '%{http_code}' -m 20 "$u")"
done

# ── 배포 백업 정리 — 위 배포/health 확인이 성공한 경로에서만 실행 ──────────────
DEPLOY_KEEP="${GLHAC_DEPLOY_KEEP-5}"
# ssh는 원격 명령 인자를 다시 셸로 해석하므로 숫자 검증을 전송 전에 마친다.
if [[ ! "$DEPLOY_KEEP" =~ ^([1-9]|[1-4][0-9]|50)$ ]]; then
  say "경고: GLHAC_DEPLOY_KEEP은 1~50 정수여야 합니다 — 백업 정리 생략" >&2
elif ! PRUNE_SCRIPT="$(cat "$APP_SRC/scripts/deploy_prune_remote.sh")"; then
  say "경고: 백업 정리 스크립트를 읽지 못했습니다 — 정리 생략" >&2
else
  say "배포 백업 정리 (종류별 최신 ${DEPLOY_KEEP}개 + 이번 태그 $TS 보호)"
  if ! "${SSH[@]}" sudo bash -s -- / "$TS" "$DEPLOY_KEEP" <<EOS
set -euo pipefail
$PRUNE_SCRIPT
EOS
  then
    say "경고: 배포 백업 정리에 실패했습니다 — 배포 성공은 유지합니다" >&2
  fi
fi
say "배포 완료 (백업 태그 $TS · 되돌리려면 bash scripts/deploy.sh --rollback)"
