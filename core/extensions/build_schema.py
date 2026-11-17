"""Package build facts, initialized before the unified accounting migration."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS extension_package_builds (
 id TEXT PRIMARY KEY, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL,
 spec_json TEXT NOT NULL, profile_json TEXT NOT NULL,
 state TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
 lease_id TEXT, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0,
 artifact_id TEXT, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_package_build_queue ON extension_package_builds(state,lease_until,created_at);
CREATE TABLE IF NOT EXISTS extension_build_artifacts (
 id TEXT PRIMARY KEY, build_id TEXT NOT NULL REFERENCES extension_package_builds(id),
 runtime_json TEXT NOT NULL, manifest_json TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS extension_build_resolutions (
 build_id TEXT PRIMARY KEY REFERENCES extension_package_builds(id),
 lock_json TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS extension_build_intents (
 id TEXT PRIMARY KEY, issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, owner_subject TEXT NOT NULL,
 build_id TEXT NOT NULL REFERENCES extension_package_builds(id), name TEXT NOT NULL,
 state TEXT NOT NULL, asset_id TEXT REFERENCES extension_assets(id), error TEXT,
 intent_kind TEXT NOT NULL DEFAULT 'install', target_asset_id TEXT, target_version INTEGER,
 created_at REAL NOT NULL, updated_at REAL NOT NULL,
 UNIQUE(issuer,tenant_id,owner_subject,build_id)
);
CREATE INDEX IF NOT EXISTS idx_build_intent_owner ON extension_build_intents(issuer,tenant_id,owner_subject,created_at);
CREATE INDEX IF NOT EXISTS idx_build_subscribers ON extension_build_intents(build_id,state);
CREATE INDEX IF NOT EXISTS idx_build_template_recovery ON extension_build_intents(target_asset_id,intent_kind,state);
CREATE INDEX IF NOT EXISTS idx_extension_build_artifact ON extension_assets(json_extract(config_json,'$.build_artifact_id')) WHERE deleted=0 AND kind='mcp';
"""
