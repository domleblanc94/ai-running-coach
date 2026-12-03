"""Append-only M5 explicit outcome/report projections and reconciliation audit."""

_TABLES = (
    "CREATE TABLE training_outcome_events(event_id TEXT PRIMARY KEY,athlete_id TEXT NOT NULL,session_id TEXT NOT NULL,prior_event_id TEXT,payload TEXT NOT NULL,canonical_revision INTEGER NOT NULL,recorded_at TEXT,legacy INTEGER NOT NULL DEFAULT 0,event_sequence INTEGER)",
    "CREATE INDEX training_outcome_session ON training_outcome_events(athlete_id,session_id,event_id)",
    "CREATE INDEX training_outcome_order ON training_outcome_events(athlete_id,session_id,event_sequence DESC)",
    "CREATE TABLE training_outcome_heads(athlete_id TEXT NOT NULL,session_id TEXT NOT NULL,event_id TEXT NOT NULL UNIQUE,revision INTEGER NOT NULL,PRIMARY KEY(athlete_id,session_id),FOREIGN KEY(event_id) REFERENCES training_outcome_events(event_id))",
    "CREATE TABLE training_outcome_intents(event_id TEXT NOT NULL,label TEXT NOT NULL,session_id TEXT NOT NULL,session_revision INTEGER NOT NULL,content_hash TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(event_id,label),FOREIGN KEY(event_id) REFERENCES training_outcome_events(event_id))",
    "CREATE TABLE training_outcome_links(event_id TEXT NOT NULL,ordinal INTEGER NOT NULL,activity_id TEXT NOT NULL,activity_revision INTEGER,role TEXT NOT NULL,exclusive INTEGER NOT NULL,detail_set_id TEXT,source_session_index INTEGER,start_seconds REAL,end_seconds REAL,fraction REAL,payload TEXT NOT NULL,PRIMARY KEY(event_id,ordinal),FOREIGN KEY(event_id) REFERENCES training_outcome_events(event_id))",
    "CREATE INDEX training_links_resource ON training_outcome_links(activity_id,event_id)",
    "CREATE INDEX training_activity_parent ON activity_relationships(parent_id,child_id,role)",
    "CREATE INDEX training_activity_child ON activity_relationships(child_id,parent_id,role)",
    "CREATE VIEW training_active_claims AS SELECT e.athlete_id,e.session_id,l.* FROM training_outcome_heads h JOIN training_outcome_events e ON e.event_id=h.event_id JOIN training_outcome_links l ON l.event_id=e.event_id WHERE json_extract(e.payload,'$.completion') IN ('completed','shortened','modified')",
    "CREATE TABLE training_report_events(report_id TEXT PRIMARY KEY,athlete_id TEXT NOT NULL,root_id TEXT NOT NULL,prior_report_id TEXT,payload TEXT NOT NULL,canonical_revision INTEGER NOT NULL,recorded_at TEXT,legacy INTEGER NOT NULL DEFAULT 0,actor TEXT,event_sequence INTEGER)",
    "CREATE INDEX training_report_root ON training_report_events(athlete_id,root_id,report_id)",
    "CREATE INDEX training_report_order ON training_report_events(athlete_id,root_id,event_sequence DESC)",
    "CREATE TABLE training_report_heads(athlete_id TEXT NOT NULL,root_id TEXT NOT NULL,report_id TEXT NOT NULL UNIQUE,revision INTEGER NOT NULL,PRIMARY KEY(athlete_id,root_id),FOREIGN KEY(report_id) REFERENCES training_report_events(report_id))",
    "CREATE TABLE training_reconciliation_issues(issue_id TEXT PRIMARY KEY,athlete_id TEXT NOT NULL,kind TEXT NOT NULL,entity_id TEXT NOT NULL,session_id TEXT,code TEXT NOT NULL,details TEXT NOT NULL,resolved INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX training_issues_scope ON training_reconciliation_issues(athlete_id,resolved,kind,session_id)",
)

# Preserve the source payload and every existing entity/revision. Projection
# heads are selected by explicit graph topology, never timestamp/ID ordering.
_LEGACY = (
    "INSERT INTO training_outcome_events(event_id,athlete_id,session_id,prior_event_id,payload,canonical_revision,recorded_at,legacy) SELECT e.id,e.athlete_id,COALESCE(json_extract(r.payload,'$.session_id'),''),json_extract(r.payload,'$.supersedes_id'),r.payload,e.revision,json_extract(r.payload,'$.recorded_at'),1 FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='outcome'",
    "INSERT INTO training_report_events(report_id,athlete_id,root_id,prior_report_id,payload,canonical_revision,recorded_at,legacy,actor) SELECT e.id,e.athlete_id,e.id,json_extract(r.payload,'$.supersedes_id'),r.payload,e.revision,json_extract(r.payload,'$.recorded_at'),1,json_extract(r.payload,'$.actor') FROM entities e JOIN revisions r USING(kind,id,revision) WHERE e.kind='report'",
    "WITH RECURSIVE ancestry(start,node,prior,athlete_id) AS (SELECT report_id,report_id,prior_report_id,athlete_id FROM training_report_events UNION SELECT a.start,p.report_id,p.prior_report_id,p.athlete_id FROM ancestry a JOIN training_report_events p ON p.report_id=a.prior AND p.athlete_id=a.athlete_id) UPDATE training_report_events SET root_id=COALESCE((SELECT node FROM ancestry WHERE start=report_id AND prior IS NULL),report_id)",
    "INSERT INTO training_outcome_heads SELECT e.athlete_id,e.session_id,e.event_id,(SELECT COUNT(*) FROM training_outcome_events x WHERE x.athlete_id=e.athlete_id AND x.session_id=e.session_id) FROM training_outcome_events e WHERE NOT EXISTS(SELECT 1 FROM training_outcome_events c WHERE c.prior_event_id=e.event_id AND c.athlete_id=e.athlete_id AND c.session_id=e.session_id) AND (SELECT COUNT(*) FROM training_outcome_events r WHERE r.athlete_id=e.athlete_id AND r.session_id=e.session_id AND r.prior_event_id IS NULL)=1 AND NOT EXISTS(SELECT prior_event_id FROM training_outcome_events b WHERE b.athlete_id=e.athlete_id AND b.session_id=e.session_id AND b.prior_event_id IS NOT NULL GROUP BY prior_event_id HAVING COUNT(*)>1) AND (WITH RECURSIVE chain(id,prior) AS (SELECT e.event_id,e.prior_event_id UNION SELECT p.event_id,p.prior_event_id FROM training_outcome_events p JOIN chain c ON p.event_id=c.prior WHERE p.athlete_id=e.athlete_id AND p.session_id=e.session_id) SELECT COUNT(*) FROM chain)=(SELECT COUNT(*) FROM training_outcome_events x WHERE x.athlete_id=e.athlete_id AND x.session_id=e.session_id)",
    "INSERT INTO training_reconciliation_issues SELECT 'legacy-outcome-chain:'||e.athlete_id||':'||e.session_id,e.athlete_id,'outcome',e.session_id,e.session_id,'ambiguous_outcome_chain',json_object('source','preserved_canonical_outcomes'),0 FROM training_outcome_events e WHERE NOT EXISTS(SELECT 1 FROM training_outcome_heads h WHERE h.athlete_id=e.athlete_id AND h.session_id=e.session_id) GROUP BY e.athlete_id,e.session_id",
    "INSERT INTO training_reconciliation_issues SELECT 'legacy-report-chain:'||r.report_id,r.athlete_id,'report',r.root_id,json_extract(r.payload,'$.session_id'),'ambiguous_report_chain',json_object('source_report_id',r.report_id),0 FROM training_report_events r WHERE (r.prior_report_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM training_report_events p WHERE p.report_id=r.prior_report_id AND p.athlete_id=r.athlete_id)) OR (SELECT COUNT(*) FROM training_report_events c WHERE c.prior_report_id=r.report_id AND c.athlete_id=r.athlete_id)>1 OR NOT EXISTS(WITH RECURSIVE chain(id,prior) AS (SELECT r.report_id,r.prior_report_id UNION SELECT p.report_id,p.prior_report_id FROM training_report_events p JOIN chain c ON p.report_id=c.prior WHERE p.athlete_id=r.athlete_id) SELECT 1 FROM chain WHERE prior IS NULL)",
    "INSERT INTO training_report_heads SELECT r.athlete_id,r.root_id,r.report_id,(SELECT COUNT(*) FROM training_report_events a WHERE a.athlete_id=r.athlete_id AND a.root_id=r.root_id) FROM training_report_events r WHERE EXISTS(SELECT 1 FROM training_report_events root WHERE root.report_id=r.root_id AND root.athlete_id=r.athlete_id AND root.prior_report_id IS NULL) AND NOT EXISTS(SELECT 1 FROM training_report_events c WHERE c.prior_report_id=r.report_id AND c.athlete_id=r.athlete_id) AND NOT EXISTS(SELECT 1 FROM training_reconciliation_issues i WHERE i.athlete_id=r.athlete_id AND i.kind='report' AND i.entity_id=r.root_id) AND (SELECT COUNT(*) FROM training_report_events l WHERE l.athlete_id=r.athlete_id AND l.root_id=r.root_id AND NOT EXISTS(SELECT 1 FROM training_report_events c WHERE c.prior_report_id=l.report_id AND c.athlete_id=l.athlete_id))=1",
)


# Supersession is the only proven order for legacy chains. Unresolved graphs
# retain NULL sequence and are explicitly labelled storage order by readers.
_ORDER = (
    "WITH RECURSIVE chain(event_id,athlete_id,session_id,depth) AS (SELECT e.event_id,e.athlete_id,e.session_id,1 FROM training_outcome_events e JOIN training_outcome_heads h ON h.athlete_id=e.athlete_id AND h.session_id=e.session_id WHERE e.prior_event_id IS NULL UNION ALL SELECT e.event_id,e.athlete_id,e.session_id,c.depth+1 FROM training_outcome_events e JOIN chain c ON e.prior_event_id=c.event_id AND e.athlete_id=c.athlete_id AND e.session_id=c.session_id) UPDATE training_outcome_events SET event_sequence=(SELECT depth FROM chain WHERE chain.event_id=training_outcome_events.event_id)",
    "WITH RECURSIVE chain(report_id,athlete_id,root_id,depth) AS (SELECT e.report_id,e.athlete_id,e.root_id,1 FROM training_report_events e JOIN training_report_heads h ON h.athlete_id=e.athlete_id AND h.root_id=e.root_id WHERE e.prior_report_id IS NULL UNION ALL SELECT e.report_id,e.athlete_id,e.root_id,c.depth+1 FROM training_report_events e JOIN chain c ON e.prior_report_id=c.report_id AND e.athlete_id=c.athlete_id AND e.root_id=c.root_id) UPDATE training_report_events SET event_sequence=(SELECT depth FROM chain WHERE chain.report_id=training_report_events.report_id)",
)


def _intent(label, field):
    # Explicit stored references only. Never substitute a session's current head.
    ref = f"COALESCE(json_extract(e.payload,'$.{field}.revision'),json_extract(e.payload,'$.intent_revision'))"
    return f"INSERT INTO training_outcome_intents SELECT e.event_id,'{label}',e.session_id,s.revision,s.content_hash,s.payload FROM training_outcome_events e JOIN entities a ON a.kind='session' AND a.id=e.session_id AND a.athlete_id=e.athlete_id JOIN revisions s ON s.kind='session' AND s.id=e.session_id AND s.revision={ref} WHERE (json_extract(e.payload,'$.{field}.content_hash')=s.content_hash AND json_extract(e.payload,'$.{field}.session_id')=e.session_id AND json(json_extract(e.payload,'$.{field}.payload'))=json(s.payload)) OR (json_type(e.payload,'$.{field}') IS NULL AND json_type(e.payload,'$.intent_revision')='integer')"


_INTENTS = (_intent('original', 'original_intent'), _intent('confirmation', 'confirmation_intent'))

_ISSUES_LINKS = (
    "INSERT INTO training_reconciliation_issues SELECT 'legacy-outcome-intent:'||e.event_id,e.athlete_id,'outcome',e.event_id,e.session_id,'unknown_intent_reference',json_object('source_event_id',e.event_id),0 FROM training_outcome_events e JOIN training_outcome_heads h ON h.event_id=e.event_id WHERE (SELECT COUNT(*) FROM training_outcome_intents i WHERE i.event_id=e.event_id)<2",
    "INSERT INTO training_reconciliation_issues SELECT 'legacy-outcome-meaning:'||e.event_id,e.athlete_id,'outcome',e.event_id,e.session_id,'unsupported_legacy_outcome',json_object('source_event_id',e.event_id),0 FROM training_outcome_events e WHERE COALESCE(json_extract(e.payload,'$.completion'),'') NOT IN ('unconfirmed','completed','shortened','modified','skipped') OR COALESCE(json_extract(e.payload,'$.disposition'),'') NOT IN ('scheduled','moved','swapped')",
    "INSERT INTO training_outcome_links SELECT e.event_id,CAST(a.key AS INTEGER),a.value,NULL,'shared',0,NULL,NULL,NULL,NULL,NULL,json_object('activity_id',a.value,'activity_revision',NULL,'role','shared','exclusive',json('false'),'allocation_basis','legacy_unallocated_association') FROM training_outcome_events e,json_each(e.payload,'$.activity_ids') a WHERE json_type(e.payload,'$.links') IS NULL",
    "INSERT INTO training_reconciliation_issues SELECT 'legacy-outcome-links:'||e.event_id,e.athlete_id,'outcome',e.event_id,e.session_id,'legacy_link_allocation_unknown',json_object('source_event_id',e.event_id),0 FROM training_outcome_events e WHERE EXISTS(SELECT 1 FROM training_outcome_links l WHERE l.event_id=e.event_id)",
    "INSERT INTO training_reconciliation_issues SELECT 'legacy-outcome-explicit-links:'||e.event_id,e.athlete_id,'outcome',e.event_id,e.session_id,'legacy_explicit_links_reconciliation',json_object('source_event_id',e.event_id),0 FROM training_outcome_events e WHERE json_array_length(e.payload,'$.links')>0",
)

_IMMUTABLE = tuple(
    f"CREATE TRIGGER {table}_immutable_{operation.lower()} BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'immutable training history'); END"
    for table in ('training_outcome_events', 'training_outcome_intents', 'training_outcome_links', 'training_report_events')
    for operation in ('UPDATE', 'DELETE')
)

SCHEMA_V4 = _TABLES + _LEGACY + _ORDER + _INTENTS + _ISSUES_LINKS + _IMMUTABLE
