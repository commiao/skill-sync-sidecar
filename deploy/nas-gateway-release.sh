#!/bin/sh
# Executed by scripts/release-nas-gateway.py on the approved NAS only.
set -eu
umask 077
PHASE=$1
ROOT=$2
D=$3
STAGE=$4
OLD=$5
OLD_IMAGE=$6
TARGET=$7
OLD_HTML=$8
NEW_HTML=$9
BACKUP="$ROOT/backups/$(basename "$STAGE")"
COMPOSE=examples/docker-compose.gateway.yml
PROTECTED='skill-sync-nas-deepseek-harness-agent skill-sync-monitor dsh-personal'
docker() { sudo -n "$D" "$@"; }
protected() { docker inspect --format '{{.Name}} {{.Id}} {{.Image}} {{.State.StartedAt}}' $PROTECTED; }
check_baseline() {
 test "$(cat "$ROOT/deployed-commit.txt")" = "$OLD"
 test "$(docker inspect --format '{{.Image}}' skill-sync-gateway)" = "$OLD_IMAGE"
 test "$(docker image inspect --format '{{.Id}}' skill-sync-sidecar:local)" = "$OLD_IMAGE"
 (cd "$ROOT" && sha256sum -c "$STAGE/old-files.sha256") > "$STAGE/baseline-check.log"
}
health() {
 docker exec "$1" python -c 'import urllib.request,json,hashlib,time,sys
for attempt in range(100):
 try:
  h=json.load(urllib.request.urlopen("http://127.0.0.1:8765/healthz",timeout=2))
  raw=urllib.request.urlopen("http://127.0.0.1:8765/",timeout=2).read()
  assert h.get("ok") is True
  assert hashlib.sha256(raw).hexdigest()==sys.argv[1],"HTTP HTML differs from frozen commit"
  print(json.dumps({"healthz_ok":True,"html_sha256":hashlib.sha256(raw).hexdigest()}));break
 except (OSError,urllib.error.URLError):time.sleep(.3)
else:raise SystemExit("Gateway did not become ready")
' "$2"
}
probe() {
 NAME="sidecar-release-probe-$(basename "$STAGE")-$3"
 docker run -d --name "$NAME" --network none --read-only --tmpfs /cache:rw,mode=1777,size=32m --tmpfs /tmp:rw,mode=1777,size=16m "$1" gateway --remote http://127.0.0.1:9 --prefix probe --cache-dir /cache/current --host 127.0.0.1 --port 8765 >/dev/null
 if health "$NAME" "$2"; then docker rm -f "$NAME" >/dev/null; else
  docker logs "$NAME" >&2; docker rm -f "$NAME" >/dev/null; return 1
 fi
}
case "$PHASE" in
 prepare)
  check_baseline
  mkdir -m 700 "$BACKUP"
  docker inspect skill-sync-gateway > "$BACKUP/gateway-inspect.private.json"
  protected > "$BACKUP/protected.before.txt"
  cp "$STAGE/old-source.tar" "$BACKUP/old-source.tar"
  cp "$STAGE/added-files.list" "$BACKUP/added-files.list"
  (cd "$ROOT" && tar -cf "$BACKUP/runtime.private.tar" .env deployed-commit.txt "$COMPOSE")
  docker tag "$OLD_IMAGE" "skill-sync-sidecar:before-$(basename "$STAGE")"
  mkdir "$STAGE/source"
  tar -xf "$STAGE/candidate.tar" -C "$STAGE/source"
  (cd "$STAGE/source" && sha256sum -c "$STAGE/candidate-files.sha256") > "$STAGE/candidate-check.log"
  docker build -t "skill-sync-sidecar:$(basename "$STAGE")" "$STAGE/source"
  NEW_IMAGE=$(docker image inspect --format '{{.Id}}' "skill-sync-sidecar:$(basename "$STAGE")")
  printf '%s\n' "$NEW_IMAGE" > "$BACKUP/candidate-image.txt"
  probe "$OLD_IMAGE" "$OLD_HTML" old > "$BACKUP/rollback-probe.log"
  probe "$NEW_IMAGE" "$NEW_HTML" candidate > "$BACKUP/candidate-probe.log"
  protected > "$BACKUP/protected.prepared.txt"
  cmp "$BACKUP/protected.before.txt" "$BACKUP/protected.prepared.txt"
  check_baseline
  printf 'prepared_image=%s\nbackup=%s\n' "$NEW_IMAGE" "$BACKUP"
  ;;
 publish)
  LOCK="$ROOT/.gateway-release.lock"
  mkdir "$LOCK"
  STARTED=0
  COMMITTED=0
  rollback() {
   (cd "$ROOT" && tar -xf "$BACKUP/old-source.tar" && tar -xf "$BACKUP/runtime.private.tar") || return 1
   while IFS= read -r FILE; do test -z "$FILE" || rm -f "$ROOT/$FILE" || return 1; done < "$BACKUP/added-files.list"
   docker tag "$OLD_IMAGE" skill-sync-sidecar:local || return 1
   (cd "$ROOT" && docker compose --env-file .env -f "$COMPOSE" up -d --no-deps --no-build skill-sync-gateway) || return 1
   health skill-sync-gateway "$OLD_HTML" > "$BACKUP/rollback-after-failure.log" || return 1
   (cd "$ROOT" && sha256sum -c "$STAGE/old-files.sha256") > "$BACKUP/restored-source.log" || return 1
   protected > "$BACKUP/protected.restored.txt" || return 1
   cmp "$BACKUP/protected.before.txt" "$BACKUP/protected.restored.txt" || return 1
  }
  finish() {
   CODE=$?
   trap - EXIT
   if [ "$CODE" -ne 0 ] && [ "$STARTED" = 1 ] && [ "$COMMITTED" = 0 ]; then
    echo release_failed_attempting_rollback=true >&2
    if ! rollback; then echo rollback_failed_lock_retained=true >&2; exit 70; fi
   fi
   rmdir "$LOCK"
   exit "$CODE"
  }
  trap finish EXIT
  check_baseline
  for FILE in .env "$COMPOSE"; do
   EXPECTED=$(tar -xOf "$BACKUP/runtime.private.tar" "$FILE" | sha256sum | cut -d ' ' -f 1)
   ACTUAL=$(sha256sum "$ROOT/$FILE" | cut -d ' ' -f 1)
   test "$EXPECTED" = "$ACTUAL"
  done
  protected > "$BACKUP/protected.pre-switch.txt"
  cmp "$BACKUP/protected.before.txt" "$BACKUP/protected.pre-switch.txt"
  NEW_IMAGE=$(cat "$BACKUP/candidate-image.txt")
  test "$(docker image inspect --format '{{.Id}}' "skill-sync-sidecar:$(basename "$STAGE")")" = "$NEW_IMAGE"
  (cd "$ROOT" && docker compose --env-file .env -f "$COMPOSE" config --quiet)
  STARTED=1
  tar -xf "$STAGE/candidate.tar" -C "$ROOT"
  while IFS= read -r FILE; do test -z "$FILE" || rm -f "$ROOT/$FILE"; done < "$STAGE/removed-files.list"
  docker tag "$NEW_IMAGE" skill-sync-sidecar:local
  (cd "$ROOT" && docker compose --env-file .env -f "$COMPOSE" up -d --no-deps --no-build skill-sync-gateway)
  test "$(docker inspect --format '{{.Image}}' skill-sync-gateway)" = "$NEW_IMAGE"
  health skill-sync-gateway "$NEW_HTML" > "$BACKUP/live-health.log"
  (cd "$ROOT" && sha256sum -c "$STAGE/candidate-files.sha256") > "$BACKUP/source-after.log"
  protected > "$BACKUP/protected.after.txt"
  cmp "$BACKUP/protected.before.txt" "$BACKUP/protected.after.txt"
  printf '%s\n' "$TARGET" > "$BACKUP/deployed-commit.new"
  cp "$BACKUP/deployed-commit.new" "$ROOT/deployed-commit.txt.new"
  mv "$ROOT/deployed-commit.txt.new" "$ROOT/deployed-commit.txt"
  COMMITTED=1
  printf 'deployed_commit=%s\nimage=%s\nprotected_containers_unchanged=true\n' "$TARGET" "$NEW_IMAGE"
  ;;
 *) echo invalid_release_phase >&2; exit 64 ;;
esac
