# Backup of Personal Data

The archive preserves user accounts and password hashes, library, history, playlists, token hashes, song aliases, OpenSubsonic catalog IDs (`subsonic_catalog_ids`), preferences, and pins. PostgreSQL creates a consistent snapshot; the archive can be inspected with the `pg_restore -l` command. Both the archive and its companion `.manifest.json` file are created with owner-only permissions (`600`). Tables that do not exist yet are skipped; the script does not conceal read errors on existing tables.

Music files and the large MusicBrainz replica are not in the archive. The MusicBrainz catalog is rebuilt separately after restoration. Song aliases and `subsonic_catalog_ids` are included in the archive so that existing links and OpenSubsonic client IDs remain intact after recovery.

To create a backup, specify the source database URL and an existing private directory:

    sh scripts/backup.sh --database-url "$DATABASE_URL" --directory "$BACKUP_DIR"

The script writes the archive and a companion `<archive>.manifest.json` containing the archive SHA-256 checksum, per-table row counts, foreign-key integrity counters, and the `subsonic_catalog_ids` digest, and prints a JSON summary. Store both files only in a private directory with restricted permissions. Do not put them into the repository, working tree, or CI artifacts. Old archives are not removed automatically.

Verify restoration only into a separate empty database, never into the production database:

    sh scripts/restore_check.sh \
      --archive "$BACKUP_FILE" \
      --manifest "${BACKUP_FILE}.manifest.json" \
      --source-database-url "$SOURCE_DATABASE_URL" \
      --database-url "$EMPTY_DATABASE_URL" \
      --require-nonempty

The check verifies the archive SHA-256 against the manifest, restores tables into the target database, confirms row counts, foreign-key integrity, and the `subsonic_catalog_ids` digest, and fails on empty restores or mismatches. It refuses to run against the `music` database, against the source database, or against any database that already contains user tables.

Music files and the MusicBrainz catalog are not protected by this archive.

## Scheduled dumps

Back up on a schedule, not by hand. The only data that cannot be reconstructed is what people created: accounts, playlists, saved songs, song links, and issued OpenSubsonic catalog IDs. The MusicBrainz catalog is rebuilt from its own source, so it does not need to be in the archive.

Run `scripts/backup.sh` (the same script described above) on a timer, for example from cron or a systemd timer. If the database runs in a container, run the script inside the database container, with `--database-url` pointing at that database, and copy the archive and its `.manifest.json` out afterwards. Keep the files in a private directory with restricted permissions and prune old ones yourself; the script never removes them.

The dump includes only the `public` schema. Foreign schemas created while the catalog is rebuilt can be very large and are not needed to restore your data. The tables `song_identity`, `song_alias`, and `subsonic_catalog_ids` are included: they keep earlier song and OpenSubsonic links valid across catalog rebuilds.

Verify restoration with `scripts/restore_check.sh` against a separate empty database, never into the production database.

## PostgreSQL client version selection

`scripts/backup.sh` and `scripts/restore_check.sh` automatically prefer the newest installed PostgreSQL client binary in order `/usr/lib/postgresql/17/bin`, `/usr/lib/postgresql/16/bin`, `/usr/lib/postgresql/15/bin` (falling back to `PATH`), or honor an explicit `APERTONODO_PG_BIN` override. When restoring an archive created by PostgreSQL 17 client tools into a PostgreSQL < 17 server, `scripts/restore_check.sh` strips unsupported `SET transaction_timeout` directives automatically.
