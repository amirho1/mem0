#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

root=/opt/mem0-production
store=/var/backups/mem0-production
install -d -m 700 "$store"
exec 9>"$store/.lock"
flock -n 9
app_name=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["appName"])' "$root/dokploy.json")
compose=(docker compose --project-name "$app_name" --file "$root/deploy/compose.yaml")
work=$(mktemp -d "$store/.work.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
stamp=$(date -u +%Y%m%dT%H%M%SZ)

for database in mem0_app mem0_vectors; do
  "${compose[@]}" exec -T postgres pg_dump --format=custom --username=postgres "$database" > "$work/$database.dump"
  "${compose[@]}" exec -T postgres pg_restore --list < "$work/$database.dump" > /dev/null
done
"${compose[@]}" exec -T api python - > "$work/history.db" <<'PY'
import pathlib
import sqlite3
import sys
import tempfile

with tempfile.TemporaryDirectory() as work:
    path = pathlib.Path(work) / 'history.db'
    with sqlite3.connect('file:/app/history/history.db?mode=ro', uri=True) as source, sqlite3.connect(path) as target:
        source.backup(target)
        if target.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            sys.exit('SQLite integrity check failed')
    with path.open('rb') as stream:
        while block := stream.read(1024 * 1024):
            sys.stdout.buffer.write(block)
PY
install -d "$work/config" "$work/config/environments"
cp "$root/dokploy.json" "$root/deploy/compose.yaml" "$root/deploy/traefik.yaml" "$root/scopes/scopes.json" "$work/config/"
cp /etc/dokploy/mem0-production-private/*.env "$work/config/environments/"
if [[ -f /etc/dokploy/mem0-production-private/github.tokens.json ]]; then
  cp /etc/dokploy/mem0-production-private/github.tokens.json "$work/config/environments/"
fi
(cd "$work" && sha256sum ./*.dump history.db config/*.json config/*.yaml config/environments/*.env > SHA256SUMS)
archive="mem0-$stamp.tar.gpg"
tar -C "$work" -cf - SHA256SUMS mem0_app.dump mem0_vectors.dump history.db config | \
  gpg --batch --quiet --pinentry-mode loopback --passphrase-file "$root/secrets/backup.passphrase" \
    --symmetric --cipher-algo AES256 --s2k-digest-algo SHA512 --output "$work/$archive"
gpg --batch --quiet --pinentry-mode loopback --passphrase-file "$root/secrets/backup.passphrase" \
    --decrypt "$work/$archive" | tar -tf - >/dev/null
mv -- "$work/$archive" "$store/$archive"
find "$store" -maxdepth 1 -type f -name 'mem0-*.tar.gpg' -mtime +14 -delete
"${compose[@]}" exec -T -e PYTHONPATH=/app api python /app/scripts/prune_request_logs.py
printf 'Encrypted backup verified at %s\n' "$store/$archive"
