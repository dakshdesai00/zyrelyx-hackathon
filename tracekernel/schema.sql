CREATE SCHEMA IF NOT EXISTS tk;
CREATE SCHEMA IF NOT EXISTS tk_graph;
SET search_path = tk;

CREATE TABLE tenants (
  id text PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE chain_heads (
  tenant_id text PRIMARY KEY REFERENCES tenants, seq bigint NOT NULL, hash text NOT NULL,
  at timestamptz NOT NULL);
CREATE TABLE usd_rates (
  tenant_id text NOT NULL REFERENCES tenants, currency text NOT NULL, rate text NOT NULL,
  PRIMARY KEY (tenant_id, currency));
CREATE TABLE accounts (
  tenant_id text NOT NULL REFERENCES tenants, id text NOT NULL, name text NOT NULL,
  currency text NOT NULL, status text NOT NULL CHECK (status IN ('ACTIVE','FROZEN')),
  balance_minor bigint NOT NULL CHECK (balance_minor >= 0),
  floor_minor bigint NOT NULL CHECK (floor_minor >= 0),
  PRIMARY KEY (tenant_id, id));
CREATE TABLE beneficiaries (
  tenant_id text NOT NULL REFERENCES tenants, id text NOT NULL, name text NOT NULL,
  currency text NOT NULL, status text NOT NULL CHECK (status IN ('APPROVED','SUSPENDED')),
  mandate_fingerprint text NOT NULL, mandate_masked text NOT NULL,
  PRIMARY KEY (tenant_id, id));
CREATE TABLE invoices (
  tenant_id text NOT NULL REFERENCES tenants, id text NOT NULL, beneficiary_id text NOT NULL,
  amount_minor bigint NOT NULL CHECK (amount_minor > 0), currency text NOT NULL,
  remit_fingerprint text NOT NULL, remit_masked text NOT NULL, raw_text text NOT NULL,
  status text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','SETTLED')), due_date date NOT NULL,
  PRIMARY KEY (tenant_id, id));
CREATE TABLE fx_quotes (
  tenant_id text NOT NULL REFERENCES tenants, id text NOT NULL, sell text NOT NULL, buy text NOT NULL,
  rate text NOT NULL, reference_rate text NOT NULL,
  quoted_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY (tenant_id, id));
CREATE TABLE policies (
  tenant_id text NOT NULL REFERENCES tenants, version int NOT NULL, hash text NOT NULL,
  body jsonb NOT NULL, active boolean NOT NULL DEFAULT false, PRIMARY KEY (tenant_id, version));
CREATE UNIQUE INDEX one_active_policy ON policies (tenant_id) WHERE active;

CREATE TABLE proposals (
  tenant_id text NOT NULL REFERENCES tenants, id text NOT NULL, idempotency_key text NOT NULL,
  payload_hash text NOT NULL, body jsonb NOT NULL, run_id text,
  status text NOT NULL CHECK (status IN ('PENDING','EXECUTED','BLOCKED','ESCALATED','REJECTED')),
  response jsonb, PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, idempotency_key));
CREATE TABLE audit_records (
  tenant_id text NOT NULL REFERENCES tenants, seq bigint NOT NULL, kind text NOT NULL,
  proposal_id text, body bytea NOT NULL, prev_hash text NOT NULL, curr_hash text NOT NULL,
  PRIMARY KEY (tenant_id, seq));
CREATE TABLE checkpoints (
  tenant_id text NOT NULL REFERENCES tenants, seq bigint NOT NULL, body jsonb NOT NULL,
  PRIMARY KEY (tenant_id, seq));
CREATE TABLE journal_entries (
  tenant_id text NOT NULL, proposal_id text NOT NULL, line int NOT NULL, account text NOT NULL,
  currency text NOT NULL, delta_minor bigint NOT NULL,
  PRIMARY KEY (tenant_id, proposal_id, line),
  FOREIGN KEY (tenant_id, proposal_id) REFERENCES proposals (tenant_id, id));
CREATE TABLE settlements (
  tenant_id text NOT NULL, invoice_id text NOT NULL, proposal_id text NOT NULL,
  PRIMARY KEY (tenant_id, invoice_id),
  FOREIGN KEY (tenant_id, proposal_id) REFERENCES proposals (tenant_id, id));
CREATE TABLE exposure_entries (
  tenant_id text NOT NULL, proposal_id text NOT NULL, corridor text NOT NULL, counterparty text,
  usd_minor bigint NOT NULL, at timestamptz NOT NULL, PRIMARY KEY (tenant_id, proposal_id),
  FOREIGN KEY (tenant_id, proposal_id) REFERENCES proposals (tenant_id, id));
CREATE INDEX exposure_by_time ON exposure_entries (tenant_id, at);
CREATE TABLE approvals (
  tenant_id text NOT NULL, proposal_id text NOT NULL, payload_hash text NOT NULL,
  status text NOT NULL DEFAULT 'PENDING'
    CHECK (status IN ('PENDING','APPROVED','REJECTED')),
  decided_by text, note text, PRIMARY KEY (tenant_id, proposal_id),
  FOREIGN KEY (tenant_id, proposal_id) REFERENCES proposals (tenant_id, id));
CREATE TABLE runs (
  tenant_id text NOT NULL REFERENCES tenants, id text NOT NULL, scenario text NOT NULL,
  status text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, id));
CREATE TABLE trace_events (
  tenant_id text NOT NULL, run_id text NOT NULL, seq bigint GENERATED ALWAYS AS IDENTITY,
  body jsonb NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_id, run_id, seq), FOREIGN KEY (tenant_id, run_id) REFERENCES runs (tenant_id, id));

CREATE TABLE llm_usage (
  day date NOT NULL, tenant_id text NOT NULL, calls int NOT NULL, PRIMARY KEY (day, tenant_id));

CREATE FUNCTION reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$;
CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE ON audit_records
  FOR EACH ROW EXECUTE FUNCTION reject_mutation();
CREATE TRIGGER journal_append_only BEFORE UPDATE OR DELETE ON journal_entries
  FOR EACH ROW EXECUTE FUNCTION reject_mutation();
CREATE TRIGGER audit_no_truncate BEFORE TRUNCATE ON audit_records
  FOR EACH STATEMENT EXECUTE FUNCTION reject_mutation();

-- Least privilege, applied per transaction with SET LOCAL ROLE so it also works through a pooler.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tk_gateway') THEN CREATE ROLE tk_gateway NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tk_agent') THEN CREATE ROLE tk_agent NOLOGIN; END IF;
  EXECUTE format('GRANT tk_gateway, tk_agent TO %I', current_user);
END $$;
GRANT USAGE ON SCHEMA tk TO tk_gateway, tk_agent;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA tk TO tk_gateway;
GRANT UPDATE ON chain_heads, accounts, invoices, proposals, approvals, policies, runs, llm_usage TO tk_gateway;
GRANT SELECT ON accounts, beneficiaries, invoices, fx_quotes, policies, proposals, settlements,
  exposure_entries, audit_records, usd_rates TO tk_agent;
