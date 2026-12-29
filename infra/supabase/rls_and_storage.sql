-- Supabase Mumbai (ap-south-1) Private Data Boundary: Roles, RLS, and Storage Policies
-- Reference script applied alongside Alembic migration 20260721_0001 in Supabase Postgres.
-- Do NOT grant BYPASSRLS, supabase_admin, or service_role to normal API or worker logins.

-- 1. Non-BYPASSRLS least-privilege workload roles
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_authenticated') THEN
        CREATE ROLE app_authenticated NOLOGIN NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_extraction_worker') THEN
        CREATE ROLE app_extraction_worker NOLOGIN NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_cleanup_worker') THEN
        CREATE ROLE app_cleanup_worker NOLOGIN NOBYPASSRLS;
    END IF;
END
$$;

-- 2. Private Supabase Storage bucket (non-public, 15 MB max upload, allowed medical MIME types)
INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
    'private-medical-records',
    'private-medical-records',
    false,
    15000000,
    ARRAY['application/pdf', 'image/jpeg', 'image/png', 'application/octet-stream']
)
ON CONFLICT (id) DO UPDATE
SET
    public = false,
    file_size_limit = EXCLUDED.file_size_limit,
    allowed_mime_types = EXCLUDED.allowed_mime_types;

-- 3. Restrictive deny policies for direct-to-storage client access.
--    All V1 uploads and signed reads are API-mediated; normal authenticated/anon browser clients
--    cannot list, create, replace, sign, or delete objects in private-medical-records even if
--    another permissive policy exists.
DROP POLICY IF EXISTS deny_direct_client_storage_select ON storage.objects;
DROP POLICY IF EXISTS deny_direct_client_storage_insert ON storage.objects;
DROP POLICY IF EXISTS deny_direct_client_storage_update ON storage.objects;
DROP POLICY IF EXISTS deny_direct_client_storage_delete ON storage.objects;
DROP POLICY IF EXISTS deny_direct_client_storage_all ON storage.objects;

CREATE POLICY deny_direct_client_storage_all
ON storage.objects
AS RESTRICTIVE
FOR ALL
TO authenticated, anon
USING (bucket_id <> 'private-medical-records')
WITH CHECK (bucket_id <> 'private-medical-records');

-- 4. Scoped workload storage access:
--    - app_authenticated may access only source parts (accounts/{account_id}/ingestions/{id}/parts/...)
--      and is NEVER permitted to read or write raw extraction outputs (.../attempts/...).
--    - app_extraction_worker and app_cleanup_worker may access both parts and attempts within
--      their derived account boundary.
DROP POLICY IF EXISTS app_workload_storage_account_scope ON storage.objects;
DROP POLICY IF EXISTS app_authenticated_source_parts_scope ON storage.objects;
DROP POLICY IF EXISTS app_worker_storage_account_scope ON storage.objects;

CREATE POLICY app_authenticated_source_parts_scope
ON storage.objects
FOR ALL
TO app_authenticated
USING (
    bucket_id = 'private-medical-records'
    AND split_part(name, '/', 1) = 'accounts'
    AND split_part(name, '/', 2) = app_private.current_account_id()
    AND split_part(name, '/', 3) = 'ingestions'
    AND split_part(name, '/', 5) = 'parts'
)
WITH CHECK (
    bucket_id = 'private-medical-records'
    AND split_part(name, '/', 1) = 'accounts'
    AND split_part(name, '/', 2) = app_private.current_account_id()
    AND split_part(name, '/', 3) = 'ingestions'
    AND split_part(name, '/', 5) = 'parts'
);

CREATE POLICY app_worker_storage_account_scope
ON storage.objects
FOR ALL
TO app_extraction_worker, app_cleanup_worker
USING (
    bucket_id = 'private-medical-records'
    AND split_part(name, '/', 1) = 'accounts'
    AND split_part(name, '/', 2) = app_private.current_account_id()
    AND split_part(name, '/', 3) = 'ingestions'
    AND split_part(name, '/', 5) IN ('parts', 'attempts')
)
WITH CHECK (
    bucket_id = 'private-medical-records'
    AND split_part(name, '/', 1) = 'accounts'
    AND split_part(name, '/', 2) = app_private.current_account_id()
    AND split_part(name, '/', 3) = 'ingestions'
    AND split_part(name, '/', 5) IN ('parts', 'attempts')
);
