#!/bin/sh
set -eu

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

# Personal data + issued OpenSubsonic catalog IDs: must match scripts/backup.sh.
PERSONAL='users user_tokens web_media_tickets web_refresh_sessions web_access_tokens user_invites tracks favorites playlists playlist_items listens playback_sessions song_identity edition_preference song_alias source_usage user_pins imports play_failures downloads news_follows news_channels news_curated_pref problem_reports ratings history_pause scrobble_accounts play_reports play_deliveries lastfm_pending podcast_subscriptions podcast_progress books book_parts book_shelf book_position subsonic_api_keys subsonic_scrobbles subsonic_catalog_ids'

psql_value() { "$PSQL" -X -qAt -v ON_ERROR_STOP=1 -d "$database_url" -c "$1"; }
psql_source_value() { "$PSQL" -X -qAt -v ON_ERROR_STOP=1 -d "$source_database_url" -c "$1"; }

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
  orphan_sql=$3
  if ! val=$(psql_value "$sql"); then
    fail "Failed to run integrity check $key"
  fi
  case "$val" in ''|*[!0-9]*) fail "Invalid integrity count for $key" ;; esac
  if ! orphans=$(psql_value "$orphan_sql"); then
    fail "Failed to run orphan check $key"
  fi
  case "$orphans" in ''|*[!0-9]*) fail "Invalid orphan count for $key" ;; esac
  if [ "$orphans" -gt 0 ]; then
    fail "Referential integrity check $key failed: $orphans orphaned rows"
  fi
  if [ -n "$integrity_result" ]; then integrity_result="$integrity_result,"; fi
  integrity_result="$integrity_result\"$key\":$val"
}

read_integrity_and_check_orphans() {
  integrity_result=
  if table_exists subsonic_api_keys && table_exists users; then
    append_integrity fk_subsonic_api_keys_users \
      "SELECT count(*) FROM public.subsonic_api_keys k JOIN public.users u ON u.id = k.user_id" \
      "SELECT count(*) FROM public.subsonic_api_keys k LEFT JOIN public.users u ON u.id = k.user_id WHERE u.id IS NULL"
  fi
  if table_exists subsonic_scrobbles && table_exists users; then
    append_integrity fk_subsonic_scrobbles_users \
      "SELECT count(*) FROM public.subsonic_scrobbles s JOIN public.users u ON u.id = s.user_id" \
      "SELECT count(*) FROM public.subsonic_scrobbles s LEFT JOIN public.users u ON u.id = s.user_id WHERE u.id IS NULL"
  fi
  if table_exists web_media_tickets && table_exists users && table_exists user_tokens; then
    append_integrity fk_web_media_tickets_parent \
      "SELECT count(*) FROM public.web_media_tickets t JOIN public.users u ON u.id = t.user_id JOIN public.user_tokens ut ON ut.token_hash = t.parent_token_hash" \
      "SELECT count(*) FROM public.web_media_tickets t LEFT JOIN public.users u ON u.id = t.user_id LEFT JOIN public.user_tokens ut ON ut.token_hash = t.parent_token_hash WHERE u.id IS NULL OR ut.token_hash IS NULL"
  fi
  if table_exists web_refresh_sessions && table_exists users && table_exists user_tokens; then
    append_integrity fk_web_refresh_sessions_parent \
      "SELECT count(*) FROM public.web_refresh_sessions s JOIN public.users u ON u.id = s.user_id JOIN public.user_tokens ut ON ut.token_hash = s.parent_token_hash" \
      "SELECT count(*) FROM public.web_refresh_sessions s LEFT JOIN public.users u ON u.id = s.user_id LEFT JOIN public.user_tokens ut ON ut.token_hash = s.parent_token_hash WHERE u.id IS NULL OR ut.token_hash IS NULL"
  fi
  if table_exists web_access_tokens && table_exists users && table_exists web_refresh_sessions && table_exists user_tokens; then
    append_integrity fk_web_access_tokens_chain \
      "SELECT count(*) FROM public.web_access_tokens a JOIN public.users u ON u.id = a.user_id JOIN public.web_refresh_sessions s ON s.session_hash = a.session_hash JOIN public.user_tokens ut ON ut.token_hash = a.parent_token_hash" \
      "SELECT count(*) FROM public.web_access_tokens a LEFT JOIN public.users u ON u.id = a.user_id LEFT JOIN public.web_refresh_sessions s ON s.session_hash = a.session_hash LEFT JOIN public.user_tokens ut ON ut.token_hash = a.parent_token_hash WHERE u.id IS NULL OR s.session_hash IS NULL OR ut.token_hash IS NULL"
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

extract_manifest_str() {
  file=$1
  key=$2
  sed -n "s/^[[:space:]]*\"$key\"[[:space:]]*:[[:space:]]*\"\\([^\"]*\\)\"[[:space:]]*,\\{0,1\\}[[:space:]]*\$/\\1/p" "$file" | head -n 1
}

extract_manifest_num() {
  file=$1
  key=$2
  sed -n "s/^[[:space:]]*\"$key\"[[:space:]]*:[[:space:]]*\\([0-9][0-9]*\\)[[:space:]]*,\\{0,1\\}[[:space:]]*\$/\\1/p" "$file" | head -n 1
}

extract_manifest_obj() {
  file=$1
  key=$2
  sed -n "s/^[[:space:]]*\"$key\"[[:space:]]*:[[:space:]]*{\\(.*\\)}[[:space:]]*,\\{0,1\\}[[:space:]]*\$/\\1/p" "$file" | head -n 1
}

json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

usage() {
  fail 'Usage: sh scripts/restore_check.sh --archive PATH [--database-url URL] [--source-database-url URL] [--manifest PATH | --no-manifest] [--require-nonempty] [--require-tables "t1 t2"]'
}

archive=
database_url=${DRILL_TARGET_DATABASE_URL:-}
source_database_url=${DRILL_SOURCE_DATABASE_URL:-}
manifest=
no_manifest=0
require_nonempty=${RESTORE_REQUIRE_NONEMPTY:-0}
require_tables=${RESTORE_REQUIRE_TABLES:-}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --archive) [ "$#" -ge 2 ] || usage; archive=$2; shift 2 ;;
    --database-url) [ "$#" -ge 2 ] || usage; database_url=$2; shift 2 ;;
    --source-database-url) [ "$#" -ge 2 ] || usage; source_database_url=$2; shift 2 ;;
    --manifest) [ "$#" -ge 2 ] || usage; manifest=$2; shift 2 ;;
    --no-manifest) no_manifest=1; shift ;;
    --require-nonempty) require_nonempty=1; shift ;;
    --require-tables) [ "$#" -ge 2 ] || usage; require_tables=$2; shift 2 ;;
    *) usage ;;
  esac
done

[ -n "$archive" ] && [ -n "$database_url" ] || usage
[ -f "$archive" ] || fail 'Archive file not found'
case "$archive" in /*) absolute_archive=$archive ;; *) absolute_archive=$(pwd)/$archive ;; esac

if [ -n "$source_database_url" ] && [ "$source_database_url" = "$database_url" ]; then
  fail 'Refusing to restore into the same database as DRILL_SOURCE_DATABASE_URL'
fi

if [ "$no_manifest" -eq 0 ] && [ -z "$manifest" ] && [ -f "$archive.manifest.json" ] && [ ! -L "$archive.manifest.json" ]; then
  manifest="$archive.manifest.json"
fi

if [ -n "$manifest" ]; then
  [ -f "$manifest" ] && [ ! -L "$manifest" ] || fail 'Manifest file not found or is a symlink'
  manifest_sha256=$(extract_manifest_str "$manifest" archive_sha256)
  [ -n "$manifest_sha256" ] || fail 'Manifest missing archive_sha256'
  actual_sha256=$(sha256_file "$archive")
  if [ "$actual_sha256" != "$manifest_sha256" ]; then
    fail "Archive SHA-256 mismatch against manifest (expected $manifest_sha256, got $actual_sha256)"
  fi
fi

PG_RESTORE=$(resolve_tool pg_restore) || fail 'pg_restore not found'
PSQL=$(resolve_tool psql) || fail 'psql not found'
if ! restore_db=$(psql_value 'SELECT current_database()'); then fail 'Failed to connect to target database'; fi

if [ -n "$source_database_url" ]; then
  target_ident=$(psql_value "SELECT system_identifier::text || ':' || current_database() FROM pg_control_system()" 2>/dev/null || printf '%s' "$restore_db")
  source_ident=$(psql_source_value "SELECT system_identifier::text || ':' || current_database() FROM pg_control_system()" 2>/dev/null || psql_source_value 'SELECT current_database()' 2>/dev/null || true)
  if [ -n "$source_ident" ] && [ "$source_ident" = "$target_ident" ]; then
    fail 'Refusing to restore into the same database as source'
  fi
fi

if ! table_count=$(psql_value "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r','p','m','f') AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'"); then
  fail 'Failed to check target database'
fi
case "$table_count" in ''|*[!0-9]*) fail 'Failed to determine table count in target database' ;; esac
if [ "$restore_db" = music ] || [ "$table_count" -gt 0 ]; then
  fail 'Restoration is allowed only to a separate empty database; music is forbidden'
fi
if ! "$PG_RESTORE" --list "$archive" >/dev/null; then fail 'File is not a readable pg_dump archive'; fi
archive_json=$(json_escape "$absolute_archive")
if ! restore_db_json=$(psql_value 'SELECT to_json(current_database())'); then fail 'Failed to read target database name'; fi
server_ver=$(psql_value 'SHOW server_version_num' 2>/dev/null || printf '0')
case "$server_ver" in ''|*[!0-9]*) server_ver=0 ;; esac
if [ "$server_ver" -gt 0 ] && [ "$server_ver" -lt 170000 ]; then
  tmp_sql=$(mktemp)
  if ! "$PG_RESTORE" --no-owner --no-privileges -f "$tmp_sql" "$archive"; then
    rm -f "$tmp_sql"
    fail 'pg_restore failed with error'
  fi
  sed '/^SET transaction_timeout =/d' "$tmp_sql" > "${tmp_sql}.filtered" && mv "${tmp_sql}.filtered" "$tmp_sql"
  if ! "$PSQL" -X -q --single-transaction -v ON_ERROR_STOP=1 --dbname="$database_url" -f "$tmp_sql" >/dev/null; then
    rm -f "$tmp_sql"
    fail 'pg_restore failed with error'
  fi
  rm -f "$tmp_sql"
else
  if ! "$PG_RESTORE" --single-transaction --exit-on-error --no-owner --no-privileges --dbname="$database_url" "$archive" >/dev/null; then
    fail 'pg_restore failed with error'
  fi
fi

read_counts_and_total
read_integrity_and_check_orphans
read_subsonic_catalog_ids_digest

manifest_verified='false'
if [ -n "$manifest" ]; then
  manifest_total=$(extract_manifest_num "$manifest" total_rows)
  manifest_counts=$(extract_manifest_obj "$manifest" counts)
  manifest_integrity=$(extract_manifest_obj "$manifest" integrity)
  manifest_digest=$(extract_manifest_str "$manifest" subsonic_catalog_ids_digest)
  [ -n "$manifest_total" ] || fail 'Manifest missing total_rows'
  [ -n "$manifest_digest" ] || fail 'Manifest missing subsonic_catalog_ids_digest'
  if [ "$total_rows" != "$manifest_total" ]; then
    fail "Restored total_rows mismatch against manifest (expected $manifest_total, got $total_rows)"
  fi
  if [ "$counts_result" != "$manifest_counts" ]; then
    fail 'Restored table counts do not match backup manifest'
  fi
  if [ "$integrity_result" != "$manifest_integrity" ]; then
    fail 'Restored referential integrity counts do not match backup manifest'
  fi
  if [ "$catalog_ids_digest" != "$manifest_digest" ]; then
    fail "Restored subsonic_catalog_ids digest mismatch (expected $manifest_digest, got $catalog_ids_digest)"
  fi
  manifest_verified='true'
fi

if [ "$require_nonempty" = '1' ] && [ "$total_rows" -le 0 ]; then
  fail 'Restored database contains 0 personal rows (--require-nonempty)'
fi

if [ -n "$require_tables" ]; then
  normalized_tables=$(printf '%s' "$require_tables" | tr ',' ' ')
  for req_tbl in $normalized_tables; do
    if ! table_exists "$req_tbl"; then
      fail "Required table missing after restore: $req_tbl"
    fi
    if ! req_rows=$(psql_value "SELECT count(*) FROM public.$req_tbl"); then
      fail "Failed to read required table $req_tbl"
    fi
    case "$req_rows" in ''|*[!0-9]*) fail "Invalid row count in required table $req_tbl" ;; esac
    if [ "$req_rows" -lt 1 ]; then
      fail "Required table is empty after restore: $req_tbl"
    fi
  done
fi

printf '{"status":"completed","archive":"%s","restore_db":%s,"total_rows":%s,"subsonic_catalog_ids_digest":"%s","manifest_verified":%s,"counts":{%s},"integrity":{%s}}\n' \
  "$archive_json" "$restore_db_json" "$total_rows" "$catalog_ids_digest" "$manifest_verified" "$counts_result" "$integrity_result"
