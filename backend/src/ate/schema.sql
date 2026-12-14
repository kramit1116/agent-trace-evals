CREATE TABLE IF NOT EXISTS projects (
  id text PRIMARY KEY,
  name text NOT NULL,
  retention_days integer NOT NULL DEFAULT 30 CHECK (retention_days > 0),
  keep_content boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
  key_hash text PRIMARY KEY,                 -- SHA-256 of the key; the key itself is never stored
  project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('ingest', 'api')),
  label text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz
);

CREATE TABLE IF NOT EXISTS datasets (
  project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  name text NOT NULL,
  PRIMARY KEY (project_id, name)
);

CREATE TABLE IF NOT EXISTS dataset_versions (
  project_id text NOT NULL,
  name text NOT NULL,
  version text NOT NULL,                      -- content hash, see datasets.py
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (project_id, name, version),
  FOREIGN KEY (project_id, name) REFERENCES datasets(project_id, name) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dataset_items (
  project_id text NOT NULL,
  name text NOT NULL,
  version text NOT NULL,
  item_id text NOT NULL,
  input jsonb NOT NULL,
  reference jsonb,
  metadata jsonb NOT NULL DEFAULT '{}',
  trace_id text,
  PRIMARY KEY (project_id, name, version, item_id),
  FOREIGN KEY (project_id, name, version) REFERENCES dataset_versions(project_id, name, version) ON DELETE CASCADE
);

-- A published version never changes. Deleting a whole project still works (cascade removes the rows
-- through the parent), but an UPDATE, or a DELETE of a single item, is refused.
CREATE OR REPLACE FUNCTION forbid_item_change() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN RAISE EXCEPTION 'dataset items are immutable'; END IF;
  IF TG_OP = 'DELETE' AND pg_trigger_depth() = 1 THEN RAISE EXCEPTION 'dataset items are immutable'; END IF;
  RETURN OLD;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS dataset_items_immutable ON dataset_items;
CREATE TRIGGER dataset_items_immutable BEFORE UPDATE OR DELETE ON dataset_items
  FOR EACH ROW EXECUTE FUNCTION forbid_item_change();

CREATE TABLE IF NOT EXISTS runs (
  id bigserial PRIMARY KEY,
  project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  dataset text NOT NULL,                      -- name@version
  label text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  versions jsonb NOT NULL                     -- metric -> evaluator version
);

CREATE TABLE IF NOT EXISTS run_scores (
  run_id bigint NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  metric text NOT NULL,
  item_id text NOT NULL,
  value double precision NOT NULL CHECK (value >= 0 AND value <= 1),
  passed boolean,
  explanation text NOT NULL DEFAULT '',
  PRIMARY KEY (run_id, metric, item_id)
);

CREATE TABLE IF NOT EXISTS labels (
  project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  judge text NOT NULL,
  judge_version text NOT NULL,
  item_key text NOT NULL,                     -- hash of item and output
  human_pass boolean NOT NULL,
  judge_pass boolean NOT NULL,
  source text NOT NULL CHECK (source IN ('human', 'ground_truth')),
  labeler text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (project_id, judge, judge_version, item_key, source)
);

-- Items shown on the labelling screen. The judge's verdict is kept here and is never sent to the labeller.
CREATE TABLE IF NOT EXISTS label_tasks (
  project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  judge text NOT NULL,
  judge_version text NOT NULL,
  item_key text NOT NULL,
  payload jsonb NOT NULL,                     -- rubric, input, reference, output
  judge_pass boolean NOT NULL,
  source text NOT NULL DEFAULT 'human' CHECK (source IN ('human', 'ground_truth')),
  ground_truth boolean,                       -- set only when the data carry a known answer
  PRIMARY KEY (project_id, judge, judge_version, item_key)
);
