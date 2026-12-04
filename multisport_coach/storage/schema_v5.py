"""M6 private course artifacts and durable elevation accounting; older schemas frozen."""
_TABLES = (
    "CREATE TABLE race_artifacts(athlete_id TEXT NOT NULL,sha256 TEXT NOT NULL,size_bytes INTEGER NOT NULL,media_type TEXT NOT NULL,PRIMARY KEY(athlete_id,sha256))",
    "CREATE TABLE race_course_versions(version_id TEXT PRIMARY KEY,athlete_id TEXT NOT NULL,event_id TEXT NOT NULL,course_id TEXT NOT NULL,route_artifact_hash TEXT NOT NULL,original_artifact_hash TEXT,parent_version_id TEXT,summary TEXT NOT NULL,material_hash TEXT NOT NULL,FOREIGN KEY(athlete_id,route_artifact_hash) REFERENCES race_artifacts(athlete_id,sha256),FOREIGN KEY(athlete_id,original_artifact_hash) REFERENCES race_artifacts(athlete_id,sha256),FOREIGN KEY(parent_version_id) REFERENCES race_course_versions(version_id))",
    "CREATE INDEX race_versions_scope ON race_course_versions(athlete_id,event_id,course_id)",
    "CREATE TABLE race_elevation_jobs(job_id TEXT PRIMARY KEY,athlete_id TEXT NOT NULL,version_id TEXT NOT NULL,state TEXT NOT NULL,deadline REAL,policy TEXT NOT NULL,checkpoint TEXT NOT NULL,error_code TEXT,result_version_id TEXT,FOREIGN KEY(version_id) REFERENCES race_course_versions(version_id),FOREIGN KEY(result_version_id) REFERENCES race_course_versions(version_id))",
    "CREATE INDEX race_jobs_scope ON race_elevation_jobs(athlete_id,version_id)",
    "CREATE TABLE race_elevation_requests(job_id TEXT NOT NULL,request_id TEXT NOT NULL,request_count INTEGER NOT NULL,decoded_bytes INTEGER NOT NULL,status TEXT NOT NULL,PRIMARY KEY(job_id,request_id),FOREIGN KEY(job_id) REFERENCES race_elevation_jobs(job_id))",
)
_IMMUTABLE = tuple(
    f"CREATE TRIGGER {table}_immutable_{operation.lower()} BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'immutable race history'); END"
    for table in ('race_artifacts', 'race_course_versions', 'race_elevation_requests')
    for operation in ('UPDATE', 'DELETE')
)
SCHEMA_V5 = _TABLES + _IMMUTABLE
