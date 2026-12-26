#!/bin/sh
set -eu
umask 077

fail() { printf '%s\n' "$*" >&2; exit 1; }

resolve_tool() {
  name=$1
  for bin_dir in "${FT011_PG_BIN:-}" "${APERTONODO_PG_BIN:-}" "${FLOWTUNE_PG_BIN:-}" /opt/homebrew/opt/postgresql@16/bin /usr/local/opt/postgresql@16/bin; do
    if [ -n "$bin_dir" ] && [ -x "$bin_dir/$name" ]; then
      printf '%s\n' "$bin_dir/$name"
      return 0
    fi
  done
  for bin_dir in /usr/lib/postgresql/17/bin /usr/lib/postgresql/16/bin /usr/lib/postgresql/15/bin /usr/lib/postgresql/*/bin; do
    if [ -x "$bin_dir/$name" ]; then
      printf '%s\n' "$bin_dir/$name"
      return 0
    fi
  done
  return 1
}

sha256_file() {
  target=$1
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$target" | awk '{print $1}'
    return 0
  fi
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$target" | awk '{print $1}'
    return 0
  fi
  if command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$target" | awk '{print $NF}'
    return 0
  fi
  fail 'No SHA-256 tool available (need sha256sum, shasum, or openssl)'
}

# Personal data + issued OpenSubsonic catalog IDs: everything a restore must bring back.
# Tables not introduced yet are skipped.
PERSONAL='users user_tokens web_media_tickets web_refresh_sessions web_access_tokens user_invites tracks favorites playlists playlist_items listens playback_sessions song_identity edition_preference song_alias source_usage user_pins imports play_failures downloads news_follows news_channels news_curated_pref problem_reports ratings history_pause scrobble_accounts play_reports play_deliveries lastfm_pending podcast_subscriptions podcast_progress books book_parts book_shelf book_position subsonic_api_keys subsonic_scrobbles subsonic_catalog_ids'

psql_value() { "$PSQL" -X -qAt -v ON_ERROR_STOP=1 -d "$database_url" -c "$1"; }

table_exists() {
  tbl=$1
  if ! exists=$(psql_value "SELECT to_regclass('public.$tbl') IS NOT NULL"); then
    fail "Failed to verify table $tbl"
  fi
  [ "$exists" = t ]
}

read_counts_and_total() {
  counts_result=
  total_rows=0
  for table in $PERSONAL; do
    if table_exists "$table"; then
      if ! rows=$(psql_value "SELECT count(*) FROM public.$table"); then
        fail "Failed to read table $table"
      fi
      case "$rows" in ''|*[!0-9]*) fail "Invalid row count in $table" ;; esac
      total_rows=$((total_rows + rows))
      if [ -n "$counts_result" ]; then counts_result="$counts_result,"; fi
      counts_result="$counts_result\"$table\":$rows"
    fi
  done
}

append_integrity() {
  key=$1
  sql=$2
  if ! val=$(psql_value "$sql"); then
    fail "Failed to run integrity check $key"
  fi
  case "$val" in ''|*[!0-9]*) fail "Invalid integrity count for $key" ;; esac
  if [ -n "$integrity_result" ]; then integrity_result="$integrity_result,"; fi
  integrity_result="$integrity_result\"$key\":$val"
}

read_integrity() {
  integrity_result=
  if table_exists subsonic_api_keys && table_exists users; then
    append_integrity fk_subsonic_api_keys_users \
      "SELECT count(*) FROM public.subsonic_api_keys k JOIN public.users u ON u.id = k.user_id"
  fi
  if table_exists subsonic_scrobbles && table_exists users; then
    append_integrity fk_subsonic_scrobbles_users \
      "SELECT count(*) FROM public.subsonic_scrobbles s JOIN public.users u ON u.id = s.user_id"
  fi
  if table_exists web_media_tickets && table_exists users && table_exists user_tokens; then
    append_integrity fk_web_media_tickets_parent \
      "SELECT count(*) FROM public.web_media_tickets t JOIN public.users u ON u.id = t.user_id JOIN public.user_tokens ut ON ut.token_hash = t.parent_token_hash"
  fi
  if table_exists web_refresh_sessions && table_exists users && table_exists user_tokens; then
    append_integrity fk_web_refresh_sessions_parent \
      "SELECT count(*) FROM public.web_refresh_sessions s JOIN public.users u ON u.id = s.user_id JOIN public.user_tokens ut ON ut.token_hash = s.parent_token_hash"
  fi
  if table_exists web_access_tokens && table_exists users && table_exists web_refresh_sessions && table_exists user_tokens; then
    append_integrity fk_web_access_tokens_chain \
      "SELECT count(*) FROM public.web_access_tokens a JOIN public.users u ON u.id = a.user_id JOIN public.web_refresh_sessions s ON s.session_hash = a.session_hash JOIN public.user_tokens ut ON ut.token_hash = a.parent_token_hash"
  fi
}

read_subsonic_catalog_ids_digest() {
  if table_exists subsonic_catalog_ids; then
    if ! catalog_ids_digest=$(psql_value "SELECT COALESCE(md5(string_agg(kind || ':' || id::text || ':' || artist_key || ':' || album_key || ':' || title_key || ':' || canonical_key, E'\n' ORDER BY kind, id)), 'empty') FROM public.subsonic_catalog_ids"); then
      fail 'Failed to compute subsonic_catalog_ids digest'
    fi
  else
    catalog_ids_digest='absent'
  fi
}

json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

usage() { fail 'Usage: sh scripts/backup.sh --database-url URL --directory DIR'; }
database_url=
directory=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --database-url) [ "$#" -ge 2 ] || usage; database_url=$2; shift 2 ;;
    --directory) [ "$#" -ge 2 ] || usage; directory=$2; shift 2 ;;
    *) usage ;;
  esac
done
[ -n "$database_url" ] && [ -n "$directory" ] || usage
[ -d "$directory" ] && [ -w "$directory" ] || fail 'Archive directory must exist and be writable'
while [ "$directory" != / ] && [ "${directory%/}" != "$directory" ]; do directory=${directory%/}; done
case "$directory" in /*) absolute_directory=$directory ;; *) absolute_directory=$(pwd)/$directory ;; esac

PG_DUMP=$(resolve_tool pg_dump) || fail 'pg_dump not found'
PSQL=$(resolve_tool psql) || fail 'psql not found'
if ! source_db_json=$(psql_value 'SELECT to_json(current_database())'); then fail 'Failed to read database name'; fi
read_counts_and_total
read_integrity
read_subsonic_catalog_ids_digest

temporary=
manifest_tmp=
cleanup() {
  if [ -n "$temporary" ]; then rm -f "$temporary"; fi
  if [ -n "$manifest_tmp" ]; then rm -f "$manifest_tmp"; fi
}
trap cleanup 0
trap 'exit 1' HUP INT TERM

while :; do
  temporary=$(mktemp "$directory/.flowtune-backup.XXXXXX") || fail 'Failed to create temporary file in archive directory'
  suffix=${temporary##*.flowtune-backup.}
  archive="$absolute_directory/flowtune-backup-$suffix.dump"
  manifest="$archive.manifest.json"
  if [ ! -e "$archive" ] && [ ! -L "$archive" ] && [ ! -e "$manifest" ] && [ ! -L "$manifest" ]; then break; fi
  rm -f "$temporary"
  temporary=
done

# The whole database minus every other table and view: the personal tables come with
# their trigger functions (--table alone would leave the triggers pointing at nothing, and
# the restore would fail), and the bulk MusicBrainz copy and all other rows stay out.
# Foreign schemas go out the same way as foreign tables: during the weekly catalog
# replacement catalog_gen_* holds tens of gigabytes. Not --schema=public: that dump also
# carries "CREATE SCHEMA public", and pg_restore --exit-on-error dies on any fresh
# database where the schema already exists (restore_check.sh, a manual restore), so the
# archive would not restore with plain tools.
quoted=$(printf "'%s'," $PERSONAL)
if ! others=$(psql_value "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND c.relname NOT IN (${quoted%,}) ORDER BY 1"); then
  fail 'Failed to list database tables'
fi
if ! foreign=$(psql_value "SELECT nspname FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema') AND nspname NOT LIKE 'pg\\_%' ORDER BY 1"); then
  fail 'Failed to list database schemas'
fi
set --
for table in $others; do set -- "$@" "--exclude-table=public.$table"; done
for schema in $foreign; do set -- "$@" "--exclude-schema=$schema"; done

if ! "$PG_DUMP" \
  --format=custom \
  --no-owner \
  --no-privileges \
  --no-blobs \
  --file="$temporary" \
  "$@" \
  "$database_url"; then
  fail 'pg_dump failed with error'
fi
chmod 600 "$temporary"
archive_sha256=$(sha256_file "$temporary")
case "$archive_sha256" in
  ''|*[!0-9a-fA-F]*) fail 'Failed to compute archive SHA-256' ;;
esac

archive_base=$(basename "$archive")
archive_base_json=$(json_escape "$archive_base")
manifest_tmp=$(mktemp "$directory/.flowtune-manifest.XXXXXX") || fail 'Failed to create temporary manifest file'
cat >"$manifest_tmp" <<EOF
{
  "format_version": 1,
  "archive": "$archive_base_json",
  "archive_sha256": "$archive_sha256",
  "source_db": $source_db_json,
  "total_rows": $total_rows,
  "subsonic_catalog_ids_digest": "$catalog_ids_digest",
  "counts": {$counts_result},
  "integrity": {$integrity_result}
}
EOF
chmod 600 "$manifest_tmp"

archive_json=$(json_escape "$archive")
manifest_json=$(json_escape "$manifest")
mv -n "$temporary" "$archive"
[ ! -e "$temporary" ] || fail 'Failed to publish archive without overwriting existing file'
temporary=
mv -n "$manifest_tmp" "$manifest"
[ ! -e "$manifest_tmp" ] || fail 'Failed to publish manifest without overwriting existing file'
manifest_tmp=

printf '{"status":"completed","archive":"%s","manifest":"%s","archive_sha256":"%s","source_db":%s,"total_rows":%s,"subsonic_catalog_ids_digest":"%s","counts":{%s},"integrity":{%s}}\n' \
  "$archive_json" "$manifest_json" "$archive_sha256" "$source_db_json" "$total_rows" "$catalog_ids_digest" "$counts_result" "$integrity_result"
