
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ops (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  op_id      TEXT    NOT NULL UNIQUE,
  store      TEXT    NOT NULL,
  op         TEXT    NOT NULL,
  args       TEXT    NOT NULL,
  writer     TEXT    NOT NULL,
  host       TEXT    NOT NULL,
  writer_t   REAL    NOT NULL,
  applied_at REAL    NOT NULL,
  outcome    TEXT    NOT NULL CHECK (outcome IN ('applied','noop','refused')),
  detail     TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ops_store_seq ON ops(store, seq);
CREATE TABLE IF NOT EXISTS orgs (
  org      TEXT PRIMARY KEY,
  org_key  TEXT NOT NULL UNIQUE,
  mission  TEXT NOT NULL DEFAULT '',
  pos      INTEGER NOT NULL,
  CHECK (length(org) BETWEEN 1 AND 60 AND org NOT GLOB '*[:@/]*')
);
CREATE TABLE IF NOT EXISTS org_fleets (
  fleet TEXT PRIMARY KEY,
  org   TEXT NOT NULL REFERENCES orgs(org) ON UPDATE CASCADE ON DELETE RESTRICT,
  pos   INTEGER NOT NULL,
  CHECK (fleet GLOB '[a-z0-9]*' AND fleet NOT GLOB '*[^a-z0-9.-]*' AND length(fleet) <= 100)
);
CREATE INDEX IF NOT EXISTS org_fleets_org ON org_fleets(org, pos);
CREATE TABLE IF NOT EXISTS org_agent_prefixes (
  prefix TEXT PRIMARY KEY,
  org    TEXT NOT NULL REFERENCES orgs(org) ON UPDATE CASCADE ON DELETE RESTRICT,
  pos    INTEGER NOT NULL,
  CHECK (length(prefix) BETWEEN 1 AND 60)
);
CREATE TABLE IF NOT EXISTS hidden (
  kind    TEXT NOT NULL CHECK (kind IN ('fleet','agent_prefix')),
  pattern TEXT NOT NULL,
  pos     INTEGER NOT NULL,
  PRIMARY KEY (kind, pattern),
  CHECK (pattern NOT GLOB '*[*]*'
         OR (kind = 'fleet' AND pattern GLOB '*[*]' AND pattern NOT GLOB '*[*]?*'))
);
CREATE TABLE IF NOT EXISTS test_kv (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  writer_t   REAL NOT NULL,
  applied_at REAL NOT NULL
);

PRAGMA user_version = 1;
