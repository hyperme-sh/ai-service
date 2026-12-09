-- Additive owner schema. Apply before enabling neutral accounting.
CREATE TABLE IF NOT EXISTS ai_accounting_requests (
 tenant_id text NOT NULL, subject_id text NOT NULL, request_id uuid NOT NULL,
 state jsonb NOT NULL, PRIMARY KEY (tenant_id, subject_id, request_id)
);
CREATE TABLE IF NOT EXISTS accounting_scope_state (
 tenant_id text NOT NULL, subject_id text NOT NULL, state jsonb NOT NULL,
 PRIMARY KEY (tenant_id, subject_id)
);
ALTER TABLE ai_accounting_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai_accounting_requests FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid='ai_accounting_requests'::regclass AND polname='request_scope') THEN
  CREATE POLICY request_scope ON ai_accounting_requests
  USING (tenant_id=current_setting('app.current_tenant_id',true)
    AND subject_id=current_setting('app.current_subject_id',true))
  WITH CHECK (tenant_id=current_setting('app.current_tenant_id',true)
    AND subject_id=current_setting('app.current_subject_id',true));
 END IF;
END $$;
