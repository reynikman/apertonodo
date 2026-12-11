-- Precomputed alphabetical artist list for /v1/artists and /v1/letters.
-- Start screen previously scanned all rows of catalog_artists (412k+) joined
-- with catalog_open_names (174k+), sorting and window-counting on every call
-- (~430 ms). Following 059_genre_artists_ready.sql, the order is materialized
-- once inside publish_catalog_open_names() and read directly by index.

CREATE TABLE IF NOT EXISTS public.catalog_alphabet_artists (
    pos integer PRIMARY KEY,
    letter text NOT NULL,
    artist_key text NOT NULL,
    name text NOT NULL
);

CREATE INDEX IF NOT EXISTS catalog_alphabet_artists_letter_pos
    ON public.catalog_alphabet_artists (letter, pos);

CREATE TABLE IF NOT EXISTS public.catalog_alphabet_artists_state (
    ready boolean PRIMARY KEY,
    total integer NOT NULL,
    built_at timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION public.build_catalog_alphabet_artists()
RETURNS void LANGUAGE plpgsql
SET work_mem = '256MB'
SET search_path = pg_catalog, public
AS $$
DECLARE
    row_total integer;
BEGIN
    PERFORM pg_advisory_xact_lock(17017);
    DELETE FROM public.catalog_alphabet_artists;
    INSERT INTO public.catalog_alphabet_artists (pos, letter, artist_key, name)
    SELECT row_number() OVER (ORDER BY artist_key)::integer,
           letter,
           artist_key,
           name
    FROM (
        SELECT DISTINCT ON (c.artist_key)
               c.artist_key,
               c.letter,
               c.name
        FROM public.catalog_artists c
        LEFT JOIN public.catalog_open_names o ON o.name = c.name
        WHERE o.listed OR NOT EXISTS (SELECT 1 FROM public.catalog_open_names)
        ORDER BY c.artist_key, c.popularity DESC, c.name
    ) one
    ORDER BY artist_key;
    SELECT count(*)::integer INTO row_total FROM public.catalog_alphabet_artists;
    DELETE FROM public.catalog_alphabet_artists_state;
    INSERT INTO public.catalog_alphabet_artists_state (ready, total) VALUES (true, row_total);
    ANALYZE public.catalog_alphabet_artists;
    ANALYZE public.catalog_alphabet_artists_state;
END
$$;

-- Catalog publication (040 + 059) + alphabetical order rebuild in the same transaction.
CREATE OR REPLACE FUNCTION public.publish_catalog_open_names()
RETURNS void LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
BEGIN
    -- Only copying precomputed rows happens under mbcopy's publication locks.
    PERFORM pg_advisory_xact_lock(17017);
    DELETE FROM public.catalog_open_names;
    INSERT INTO public.catalog_open_names (name, mbid, listed)
        SELECT name, mbid, listed FROM pg_temp.catalog_open_names_pending;
    DELETE FROM public.catalog_open_genres;
    INSERT INTO public.catalog_open_genres SELECT * FROM pg_temp.catalog_open_genres_pending;
    ANALYZE public.catalog_open_names;
    TRUNCATE pg_temp.catalog_open_names_pending, pg_temp.catalog_open_genres_pending,
             pg_temp.catalog_open_names_pending_state;
    PERFORM public.build_catalog_genre_artists();
    PERFORM public.build_catalog_alphabet_artists();
END
$$;

-- Production already has a published catalog: build alphabetical order on deploy.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.catalog_open_names) THEN
        PERFORM public.build_catalog_alphabet_artists();
    END IF;
END
$$;
