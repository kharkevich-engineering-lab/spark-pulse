BEGIN TRANSACTION;
CREATE TABLE auth_pending (
	state_hash VARCHAR(64) NOT NULL, 
	nonce VARCHAR(128) NOT NULL, 
	return_to TEXT NOT NULL, 
	expires_at FLOAT NOT NULL, 
	PRIMARY KEY (state_hash)
);
CREATE TABLE benchmarks (
	benchmark_id VARCHAR(128) NOT NULL, 
	record JSON NOT NULL, 
	PRIMARY KEY (benchmark_id)
);
CREATE TABLE blobs (
	scope VARCHAR(255) NOT NULL, 
	path VARCHAR(2048) NOT NULL, 
	content BLOB NOT NULL, 
	mode INTEGER NOT NULL, 
	digest VARCHAR(64) NOT NULL, 
	PRIMARY KEY (scope, path)
);
CREATE TABLE cluster_ca (
	name VARCHAR(32) NOT NULL, 
	cert_pem TEXT NOT NULL, 
	key_sealed TEXT NOT NULL, 
	created_at FLOAT NOT NULL, 
	PRIMARY KEY (name)
);
CREATE TABLE cluster_known_hosts (
	pattern VARCHAR(300) NOT NULL, 
	algorithm VARCHAR(64) NOT NULL, 
	entry TEXT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (pattern, algorithm)
);
CREATE TABLE cluster_library_files (
	kind VARCHAR(32) NOT NULL, 
	path VARCHAR(400) NOT NULL, 
	content BLOB NOT NULL, 
	sha256 VARCHAR(64) NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (kind, path)
);
CREATE TABLE cluster_secrets (
	name VARCHAR(32) NOT NULL, 
	version INTEGER NOT NULL, 
	sealed TEXT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (name)
);
CREATE TABLE cluster_settings (
	name VARCHAR(32) NOT NULL, 
	version INTEGER NOT NULL, 
	body TEXT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (name)
);
CREATE TABLE cluster_ssh_identity (
	name VARCHAR(32) NOT NULL, 
	public TEXT NOT NULL, 
	private_sealed TEXT NOT NULL, 
	created_at FLOAT NOT NULL, 
	PRIMARY KEY (name)
);
CREATE TABLE container_runs (
	container_id VARCHAR(12) NOT NULL, 
	deployment_id VARCHAR(128) NOT NULL, 
	recorded_at FLOAT NOT NULL, 
	PRIMARY KEY (container_id)
);
CREATE TABLE control_lease (
	name VARCHAR(64) NOT NULL, 
	holder VARCHAR(255) NOT NULL, 
	url VARCHAR(512) NOT NULL, 
	term BIGINT NOT NULL, 
	expires_at FLOAT NOT NULL, 
	agent_port INTEGER NOT NULL, 
	PRIMARY KEY (name)
);
CREATE TABLE deployment_events (
	seq INTEGER NOT NULL, 
	event_id VARCHAR(64) NOT NULL, 
	resource VARCHAR(128) NOT NULL, 
	resource_type VARCHAR(32) NOT NULL, 
	event_type VARCHAR(64) NOT NULL, 
	severity VARCHAR(16) NOT NULL, 
	node VARCHAR(255) NOT NULL, 
	message TEXT NOT NULL, 
	timestamp VARCHAR(64) NOT NULL, 
	recorded_at FLOAT NOT NULL, 
	PRIMARY KEY (seq)
);
CREATE TABLE deployments (
	id VARCHAR(128) NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	runtime VARCHAR(32) NOT NULL, 
	created_at VARCHAR(64) NOT NULL, 
	record JSON NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE doctor_events (
	seq INTEGER NOT NULL, 
	event_id VARCHAR(64) NOT NULL, 
	node_id VARCHAR(128) NOT NULL, 
	ts VARCHAR(64) NOT NULL, 
	recorded_at FLOAT NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	"trigger" VARCHAR(16) NOT NULL, 
	principal VARCHAR(255) NOT NULL, 
	"check" VARCHAR(128) NOT NULL, 
	status_from VARCHAR(16) NOT NULL, 
	status_to VARCHAR(16) NOT NULL, 
	via VARCHAR(16) NOT NULL, 
	action TEXT NOT NULL, 
	applied BOOLEAN, 
	detail TEXT NOT NULL, 
	report JSON, 
	PRIMARY KEY (seq)
);
CREATE TABLE enrollment_nodes (
	node_id VARCHAR(128) NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	entry JSON NOT NULL, 
	PRIMARY KEY (node_id)
);
CREATE TABLE enrollment_tokens (
	token_hash VARCHAR(128) NOT NULL, 
	grant JSON NOT NULL, 
	PRIMARY KEY (token_hash)
);
CREATE TABLE issued_certificates (
	serial VARCHAR(64) NOT NULL, 
	node_id VARCHAR(128) NOT NULL, 
	not_after FLOAT NOT NULL, 
	sealed TEXT NOT NULL, 
	PRIMARY KEY (serial)
);
CREATE TABLE mcp_confirm_used (
	digest VARCHAR(64) NOT NULL, 
	expires_at FLOAT NOT NULL, 
	PRIMARY KEY (digest)
);
CREATE TABLE mcp_tasks (
	task_id VARCHAR(64) NOT NULL, 
	subject VARCHAR(512) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	status_message TEXT NOT NULL, 
	created_at VARCHAR(40) NOT NULL, 
	last_updated_at VARCHAR(40) NOT NULL, 
	finished FLOAT, 
	result JSON, 
	error JSON, 
	term BIGINT NOT NULL, 
	PRIMARY KEY (task_id)
);
CREATE TABLE meta (
	"key" VARCHAR(128) NOT NULL, 
	value TEXT NOT NULL, 
	PRIMARY KEY ("key")
);
INSERT INTO "meta" VALUES('schema_version','1');
CREATE TABLE node_event_cursors (
	node_id VARCHAR(128) NOT NULL, 
	boot_epoch BIGINT NOT NULL, 
	seq BIGINT NOT NULL, 
	PRIMARY KEY (node_id)
);
CREATE TABLE node_event_marks (
	node_id VARCHAR(128) NOT NULL, 
	origin VARCHAR(32) NOT NULL, 
	origin_epoch BIGINT NOT NULL, 
	max_seq BIGINT NOT NULL, 
	PRIMARY KEY (node_id, origin, origin_epoch)
);
CREATE TABLE node_events (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	node_id VARCHAR(128) NOT NULL, 
	boot_epoch BIGINT NOT NULL, 
	seq BIGINT, 
	origin VARCHAR(32) NOT NULL, 
	origin_epoch BIGINT, 
	origin_seq BIGINT, 
	kind VARCHAR(64) NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	severity INTEGER NOT NULL, 
	pid INTEGER NOT NULL, 
	comm VARCHAR(64) NOT NULL, 
	container_id VARCHAR(128) NOT NULL, 
	run_id VARCHAR(128) NOT NULL, 
	cgroup_id BIGINT NOT NULL, 
	detail TEXT NOT NULL, 
	time_unix_ms BIGINT NOT NULL, 
	recorded_at FLOAT NOT NULL, 
	CONSTRAINT uq_node_events_origin UNIQUE (node_id, origin, origin_epoch, origin_seq)
);
CREATE TABLE node_health (
	node_id VARCHAR(64) NOT NULL, 
	findings JSON NOT NULL, 
	readings JSON NOT NULL, 
	checked_at FLOAT, 
	readings_at FLOAT, 
	stale BOOLEAN NOT NULL, 
	stale_reason TEXT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (node_id)
);
CREATE TABLE nodes (
	id VARCHAR(128) NOT NULL, 
	address VARCHAR(255) NOT NULL, 
	is_control_plane BOOLEAN NOT NULL, 
	record JSON NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE oauth_clients (
	client_id VARCHAR(512) NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	client_name TEXT NOT NULL, 
	redirect_uris JSON NOT NULL, 
	token_endpoint_auth_method VARCHAR(32) NOT NULL, 
	client_secret_hash VARCHAR(64) NOT NULL, 
	created_at FLOAT NOT NULL, 
	metadata JSON NOT NULL, 
	PRIMARY KEY (client_id)
);
CREATE TABLE oauth_codes (
	code_hash VARCHAR(64) NOT NULL, 
	client_id VARCHAR(512) NOT NULL, 
	redirect_uri TEXT NOT NULL, 
	code_challenge VARCHAR(128) NOT NULL, 
	scope TEXT NOT NULL, 
	resource TEXT NOT NULL, 
	user JSON NOT NULL, 
	expires_at FLOAT NOT NULL, 
	PRIMARY KEY (code_hash)
);
CREATE TABLE oauth_pending (
	key_hash VARCHAR(64) NOT NULL, 
	session_hash VARCHAR(64) NOT NULL, 
	payload JSON NOT NULL, 
	expires_at FLOAT NOT NULL, 
	PRIMARY KEY (key_hash)
);
CREATE TABLE oauth_tokens (
	token_hash VARCHAR(64) NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	client_id VARCHAR(512) NOT NULL, 
	family VARCHAR(64) NOT NULL, 
	scope TEXT NOT NULL, 
	resource TEXT NOT NULL, 
	user JSON NOT NULL, 
	expires_at FLOAT NOT NULL, 
	created_at FLOAT NOT NULL, 
	revoked BOOLEAN NOT NULL, 
	PRIMARY KEY (token_hash)
);
CREATE TABLE recipe_customizations (
	recipe_id VARCHAR(255) NOT NULL, 
	overrides JSON NOT NULL, 
	PRIMARY KEY (recipe_id)
);
CREATE TABLE run_footprints (
	intent_hash VARCHAR(64) NOT NULL, 
	node_gib INTEGER NOT NULL, 
	peak_bytes BIGINT NOT NULL, 
	samples INTEGER NOT NULL, 
	deployment_id VARCHAR(64) NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (intent_hash, node_gib)
);
CREATE TABLE scheduled_deploys (
	id VARCHAR(64) NOT NULL, 
	model VARCHAR(512) NOT NULL, 
	download_job_id VARCHAR(64) NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	recipe_id VARCHAR(255) NOT NULL, 
	request JSON NOT NULL, 
	deployment_id VARCHAR(128) NOT NULL, 
	error VARCHAR(2048) NOT NULL, 
	created_at VARCHAR(64) NOT NULL, 
	finished_at VARCHAR(64) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE sessions (
	token VARCHAR(128) NOT NULL, 
	access_token TEXT NOT NULL, 
	refresh_token TEXT NOT NULL, 
	expires_at FLOAT NOT NULL, 
	created_at VARCHAR(64) NOT NULL, 
	user JSON NOT NULL, 
	PRIMARY KEY (token)
);
CREATE INDEX ix_sessions_expires_at ON sessions (expires_at);
CREATE INDEX ix_oauth_codes_expires_at ON oauth_codes (expires_at);
CREATE INDEX ix_oauth_tokens_family ON oauth_tokens (family);
CREATE INDEX ix_oauth_tokens_client_id ON oauth_tokens (client_id);
CREATE INDEX ix_oauth_tokens_expires_at ON oauth_tokens (expires_at);
CREATE INDEX ix_oauth_pending_expires_at ON oauth_pending (expires_at);
CREATE INDEX ix_auth_pending_expires_at ON auth_pending (expires_at);
CREATE INDEX ix_mcp_tasks_finished ON mcp_tasks (finished);
CREATE INDEX ix_blobs_digest ON blobs (digest);
CREATE INDEX ix_deployment_events_resource ON deployment_events (resource);
CREATE INDEX ix_deployment_events_recorded_at ON deployment_events (recorded_at);
CREATE UNIQUE INDEX ix_deployment_events_event_id ON deployment_events (event_id);
CREATE INDEX ix_deployment_events_event_type ON deployment_events (event_type);
CREATE INDEX ix_deployment_events_resource_recorded ON deployment_events (resource, recorded_at);
CREATE INDEX ix_deployments_status ON deployments (status);
CREATE INDEX ix_deployments_runtime ON deployments (runtime);
CREATE INDEX ix_doctor_events_recorded_at ON doctor_events (recorded_at);
CREATE INDEX ix_doctor_events_node_recorded ON doctor_events (node_id, recorded_at);
CREATE UNIQUE INDEX ix_doctor_events_event_id ON doctor_events (event_id);
CREATE INDEX ix_doctor_events_node_id ON doctor_events (node_id);
CREATE INDEX ix_node_events_kind ON node_events (kind);
CREATE INDEX ix_node_events_recorded_at ON node_events (recorded_at);
CREATE INDEX ix_node_events_node_id_id ON node_events (node_id, id);
CREATE INDEX ix_container_runs_recorded_at ON container_runs (recorded_at);
CREATE INDEX ix_container_runs_deployment_id ON container_runs (deployment_id);
CREATE INDEX ix_scheduled_deploys_status ON scheduled_deploys (status);
CREATE INDEX ix_scheduled_deploys_model ON scheduled_deploys (model);
CREATE INDEX ix_scheduled_deploys_download_job_id ON scheduled_deploys (download_job_id);
CREATE INDEX ix_nodes_is_control_plane ON nodes (is_control_plane);
CREATE INDEX ix_nodes_address ON nodes (address);
CREATE INDEX ix_enrollment_nodes_state ON enrollment_nodes (state);
CREATE INDEX ix_issued_certificates_node_id ON issued_certificates (node_id);
CREATE INDEX ix_mcp_confirm_used_expires_at ON mcp_confirm_used (expires_at);
DELETE FROM "sqlite_sequence";
COMMIT;
