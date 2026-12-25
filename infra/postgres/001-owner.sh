#!/bin/sh
# The official entrypoint may run or source this file. Keep shell options local.
(
    set -eu
    psql -X -v ON_ERROR_STOP=1 --username postgres --dbname "$POSTGRES_DB" <<'SQL'
BEGIN;
REVOKE ALL ON DATABASE postgres, template1 FROM PUBLIC;
DO $init$
DECLARE
    db text := current_database();
    owner_role text := db || '_owner';
    app_role text := db || '_app';
    pass text := btrim(pg_read_file('/run/secrets/application'), E'\r\n');
BEGIN
    IF db NOT IN ('catalog', 'inventory', 'pricing', 'order', 'payment')
       OR pass !~ '^[A-Za-z0-9_-]{43}$' THEN
        RAISE EXCEPTION 'Invalid database identity or application secret';
    END IF;
    EXECUTE format('CREATE ROLE %I NOLOGIN', owner_role);
    EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', app_role, pass);
    EXECUTE format('ALTER DATABASE %I OWNER TO %I', db, owner_role);
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', db);
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', db, app_role);
    REVOKE ALL ON SCHEMA public FROM PUBLIC;
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', app_role);

    CREATE TABLE public.schema_migrations (
        version integer PRIMARY KEY,
        instance_id uuid NOT NULL DEFAULT gen_random_uuid()
    );
    INSERT INTO public.schema_migrations (version) VALUES (1);
    EXECUTE format('ALTER TABLE public.schema_migrations OWNER TO %I', owner_role);
    EXECUTE format('GRANT SELECT ON public.schema_migrations TO %I', app_role);
END
$init$;
COMMIT;
SQL
)
