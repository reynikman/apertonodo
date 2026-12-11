-- Serialize alphabet artist rebuilds with catalog publication lock (17017)
-- and materialize per-(letter, artist_key) representatives so letter_artists
-- and letters remain 100% equivalent to the live queries even if a key appears
-- under multiple letters.

CREATE TABLE IF NOT EXISTS public.catalog_letter_artists (
    letter text NOT NULL,
    pos integer NOT NULL,
    artist_key text NOT NULL,
    name text NOT NULL,
    PRIMARY KEY (letter, pos)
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

    DELETE FROM public.catalog_letter_artists;
    INSERT INTO public.catalog_letter_artists (letter, pos, artist_key, name)
    SELECT letter,
           row_number() OVER (PARTITION BY letter ORDER BY artist_key)::integer,
           artist_key,
           name
    FROM (
        SELECT DISTINCT ON (c.letter, c.artist_key)
               c.letter,
               c.artist_key,
               c.name
        FROM public.catalog_artists c
        LEFT JOIN public.catalog_open_names o ON o.name = c.name
        WHERE o.listed OR NOT EXISTS (SELECT 1 FROM public.catalog_open_names)
        ORDER BY c.letter, c.artist_key, c.popularity DESC, c.name
    ) one
    ORDER BY letter, artist_key;

    SELECT count(*)::integer INTO row_total FROM public.catalog_alphabet_artists;
    DELETE FROM public.catalog_alphabet_artists_state;
    INSERT INTO public.catalog_alphabet_artists_state (ready, total) VALUES (true, row_total);
    ANALYZE public.catalog_alphabet_artists;
    ANALYZE public.catalog_letter_artists;
    ANALYZE public.catalog_alphabet_artists_state;
END
$$;

-- Reconcile existing installations atomically under publication lock 17017,
-- including 063 deployments where ready=true was built with an empty catalog_open_names.
DO $$
BEGIN
    PERFORM pg_advisory_xact_lock(17017);
    IF EXISTS (SELECT 1 FROM public.catalog_open_names)
       OR EXISTS (SELECT 1 FROM public.catalog_alphabet_artists_state WHERE ready) THEN
        PERFORM public.build_catalog_alphabet_artists();
    END IF;
END
$$;
