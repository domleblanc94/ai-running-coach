from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import json
import sqlite3
import tempfile
import time
import unittest

from multisport_coach.storage import Database, StorageError, Transaction, canonical, digest
from multisport_coach.storage.database import MIGRATIONS
from multisport_coach.storage.training_repository import TrainingRepository


class TrainingStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'canonical.sqlite'
        self.db = Database(self.path)
        self.db.initialize()
        self.lease = self.db.acquire_lease('fixture', ttl=600)
        self.repo = TrainingRepository(self.db)
        with self.db.transaction(self.lease) as tx:
            tx.put('plan','plan','athlete',{'title':'Synthetic plan','goal_ids':[],'dependencies':{}},0)
            for index in range(1,5):
                tx.put('session','s'+str(index),'athlete',{'plan_id':'plan','sport':'running','date':'2026-12-0'+str(index+3),'instructions':'Synthetic intent','duration_minutes':30},0)
            tx.put('session','other-session','other-athlete',{'plan_id':'other','sport':'running','date':'2026-12-04','instructions':'Other tenant'},0)
            for activity_id in ('activity','second','parent','child','sibling'):
                tx.put('activity',activity_id,'athlete',{'source':'garmin_personal','account_scope':'account','sport':'running','distance_m':0 if activity_id=='second' else 1000,'duration_seconds':600},0)
            tx.put('activity','other-activity','other-athlete',{'source':'garmin_personal','account_scope':'other'},0)
            tx.connection.execute("INSERT INTO ingest_accounts(account_id,athlete_id,provider) VALUES('account','athlete','garmin')")
        self.detail('old','activity')
        self.detail('parent-detail','parent')

    def detail(self, detail_id, activity_id, revision=None, *, unknown=False):
        with self.db.transaction(self.lease) as tx:
            activity = tx.get('activity',activity_id)
            revision = revision or activity['revision']
            metadata = {'metadata':{'bucket_seconds':30,'session_structure':'multisession_complete'},'relationships':[{'kind':'parent','index':0,'availability':'available','start_elapsed_seconds':0,'end_elapsed_seconds':600}]+[{'kind':'leg','index':index,'source_session_index':index,'availability':'unknown' if unknown else 'available','start_elapsed_seconds':None if unknown else index*300,'end_elapsed_seconds':None if unknown else (index+1)*300,'duration_seconds':300,'distance_m':500,'sport':'running'} for index in (0,1)]}
            tx.connection.execute('INSERT INTO detail_sets VALUES(?,?,?,?,?,?,?,?,?,?)',(detail_id,'account',activity_id,revision,1,'fixture','source-'+detail_id,'content-'+detail_id,canonical(metadata),0))
            tx.connection.executemany('INSERT INTO detail_samples VALUES(?,?,?,?)',[(detail_id,index,index*30,canonical({'elapsed_seconds':index*30,'distance_m':None})) for index in range(21)])
            tx.connection.execute('INSERT INTO current_detail_sets VALUES(?,?,?) ON CONFLICT(account_id,activity_id) DO UPDATE SET detail_set_id=excluded.detail_set_id',('account',activity_id,detail_id))

    def payload(self, tx, session='s1', completion='completed', links=None, *, head=None, disposition=None):
        current = self.repo.effective(tx,'athlete',session) if head is None else head
        intent = self.repo.intent(tx,'athlete',session)
        return {'schema_version':1,'session_id':session,'completion':completion,'disposition':disposition or (current['disposition'] if current else 'scheduled'),'links':links or [],'activity_ids':[],'report_ids':[],'experienced_date':None,'actual_sport':None,'supersedes_id':current['id'] if current else None,'actor':'synthetic-human','actor_role':'human','recorded_at':'2026-12-03T12:00:00Z','timezone':'UTC','original_intent':current['original_intent'] if current else intent,'before_intent':intent,'intent_at_event':intent,'confirmation_intent':intent if completion in {'completed','shortened','modified'} else None,'after_intent':None,'group_id':None,'comment':'Explicit fixture report','correction_reason':'Explicit fixture correction'}

    def confirm(self, event_id, session='s1', completion='completed', links=None, **extra):
        with self.db.transaction(self.lease) as tx:
            data = self.payload(tx,session,completion,links)
            data.update(extra)
            return tx.command('confirm:'+session,event_id,{'id':event_id,'payload':data},lambda:self.repo.append(tx,'athlete',event_id,data,data['supersedes_id']))

    def test_whole_exclusivity_and_explicit_unconfirmation_release_without_history_loss(self):
        whole = {'activity_id':'activity','role':'whole','exclusive':True}
        first = self.confirm('first',links=[whole])
        with self.assertRaises(StorageError):
            self.confirm('conflict',session='s2',links=[whole])
        released = self.confirm('release',completion='unconfirmed')
        self.assertEqual(released['links'],[])
        second = self.confirm('new-owner',session='s2',links=[whole])
        self.assertEqual(second['links'][0]['activity_revision'],1)
        with self.db.read() as tx:
            self.assertEqual(len(self.repo.history(tx,'athlete','s1')['items']),2)
            self.assertEqual(len(self.repo.active_links(tx,'athlete',activity_ids=['activity'])),1)
            self.assertIsNone(tx.get('outcome','conflict'))

    def test_cross_detail_versions_conflict_but_touching_nonoverlapping_ranges_are_allowed(self):
        self.detail('refreshed','activity')
        self.confirm('old-component',links=[{'activity_id':'activity','role':'component','exclusive':True,'detail_set_id':'old','source_session_index':0}])
        with self.assertRaises(StorageError):
            self.confirm('same-physical-component',session='s2',links=[{'activity_id':'activity','role':'component','exclusive':True,'detail_set_id':'refreshed','source_session_index':0}])
        self.confirm('other-component',session='s2',links=[{'activity_id':'activity','role':'component','exclusive':True,'detail_set_id':'refreshed','source_session_index':1}])
        with self.db.read() as tx:
            links = self.repo.active_links(tx,'athlete',activity_ids=['activity'])
            self.assertEqual({link['detail_set_id'] for link in links},{'old','refreshed'})
            self.assertEqual({link['resource_bounds']['start_seconds'] for link in links},{0,300})

    def test_shared_unallocated_component_is_not_a_measured_allocation_and_fractions_are_bounded(self):
        shared = {'activity_id':'activity','role':'shared','exclusive':False,'detail_set_id':'old','source_session_index':0}
        first = self.confirm('association-one',links=[shared])
        self.confirm('association-two',session='s2',links=[shared])
        self.assertEqual(first['links'][0]['allocation_basis'],'unallocated_intent_association')
        self.assertNotIn('elapsed_range',first['links'][0])
        self.assertIn('resource_bounds',first['links'][0])
        with self.assertRaises(StorageError):
            self.confirm('exclusive-cannot-bypass',session='s3',links=[{'activity_id':'activity','role':'whole','exclusive':True}])
        self.confirm('fraction-one',links=[{'activity_id':'second','role':'shared','exclusive':False,'allocation':{'fraction':.6}}])
        self.confirm('fraction-two',session='s2',links=[{'activity_id':'second','role':'shared','exclusive':False,'allocation':{'fraction':.4}}])
        with self.assertRaises(StorageError):
            self.confirm('fraction-over',session='s3',links=[{'activity_id':'second','role':'shared','exclusive':False,'allocation':{'fraction':.1}}])
        with self.assertRaises(Exception):
            self.confirm('fraction-zero',session='s4',links=[{'activity_id':'second','role':'shared','exclusive':False,'allocation':{'fraction':0}}])

    def test_parent_whole_and_child_claim_conflict_and_scope_query_is_indexed(self):
        with self.db.transaction(self.lease) as tx:
            tx.connection.execute("INSERT INTO activity_relationships VALUES('parent','child','leg',0,'parent-detail')")
            tx.connection.execute("INSERT INTO activity_relationships VALUES('parent','sibling','leg',1,'parent-detail')")
        self.confirm('parent-owner',links=[{'activity_id':'parent','role':'whole','exclusive':True}])
        with self.assertRaises(StorageError):
            self.confirm('child-double',session='s2',links=[{'activity_id':'child','role':'whole','exclusive':True}])
        self.confirm('parent-release',completion='unconfirmed')
        self.confirm('first-leg',links=[{'activity_id':'child','role':'whole','exclusive':True}])
        statements = []
        with self.db.transaction(self.lease) as tx:
            tx.connection.set_trace_callback(statements.append)
            data = self.payload(tx,'s2','completed',[{'activity_id':'sibling','role':'whole','exclusive':True}])
            self.repo.append(tx,'athlete','second-leg',data,None)
        scoped = [sql for sql in statements if 'SELECT payload FROM training_active_claims' in sql]
        self.assertTrue(scoped)
        self.assertTrue(all('activity_id IN (' in sql and 'LIMIT 5001' in sql for sql in scoped))

    def test_comment_correction_keeps_observation_pins_until_explicit_refresh(self):
        whole = {'activity_id':'activity','role':'whole','exclusive':True}
        original = self.confirm('original',links=[whole])
        with self.db.transaction(self.lease) as tx:
            tx.put('activity','activity','athlete',dict(tx.get('activity','activity')['payload'],distance_m=2000),1)
        self.detail('new-observation','activity',revision=2)
        corrected = self.confirm('comment-only',links=[whole],comment='Only subjective text changed')
        self.assertEqual(corrected['links'][0]['activity_revision'],1)
        self.assertEqual(corrected['links'][0]['captured_detail_set_id'],'old')
        refreshed = self.confirm('explicit-refresh',links=[whole],refresh_observations=True)
        self.assertEqual(refreshed['links'][0]['activity_revision'],2)
        self.assertEqual(refreshed['links'][0]['captured_detail_set_id'],'new-observation')
        self.assertEqual(refreshed['original_intent'],original['original_intent'])

    def test_independent_connection_corrections_race_one_effective_head(self):
        base = self.confirm('base',completion='unconfirmed')
        with self.db.read() as tx:
            data = self.payload(tx,completion='completed')
        def correct(index):
            db = Database(self.path)
            repository = TrainingRepository(db)
            try:
                with db.transaction(self.lease) as tx:
                    return tx.command('race','request-'+str(index),data,lambda:repository.append(tx,'athlete','race-'+str(index),data,base['id']))['id']
            except StorageError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(correct,range(2)))
        self.assertEqual(sum(result.startswith('race-') for result in results),1)
        self.assertIn('stale_revision',results)
        with self.db.read() as tx:
            self.assertEqual(self.repo.effective(tx,'athlete','s1')['head_revision'],2)
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM command_receipts WHERE scope='race'").fetchone()[0],1)
            self.assertEqual(tx.count('outcome','athlete'),2)

    def test_independent_connection_recording_claim_races_cannot_double_allocate(self):
        for role,activity,sessions in [('whole','second',('s1','s2')),('shared','activity',('s3','s4'))]:
            with self.db.read() as tx:
                payloads = [self.payload(tx,session,'completed',[dict({'activity_id':activity,'role':role,'exclusive':role=='whole'},**({'allocation':{'fraction':.6}} if role=='shared' else {}))]) for session in sessions]
            def claim(index):
                db=Database(self.path)
                repository=TrainingRepository(db)
                event_id=role+'-race-'+str(index)
                try:
                    with db.transaction(self.lease) as tx:
                        tx.command('claim-race:'+role,event_id,payloads[index],lambda:repository.append(tx,'athlete',event_id,payloads[index],None))
                        return 'committed'
                except StorageError as error:
                    return error.code
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(claim,range(2)))
            self.assertEqual(sorted(results),['committed','invalid_input'])
        with self.db.read() as tx:
            self.assertEqual(tx.count('outcome','athlete'),2)
            self.assertEqual(len(self.repo.active_links(tx,'athlete')),2)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM coaching_attempts').fetchone()[0],0)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM ingest_requests').fetchone()[0],0)

    def test_mid_swap_failure_rolls_back_sessions_heads_receipt_clocks_and_outbox(self):
        def operation(tx, fail):
            before = {session:self.repo.intent(tx,'athlete',session) for session in ('s1','s2')}
            result = []
            for index,session in enumerate(('s1','s2')):
                current = tx.get('session',session)
                tx.put('session',session,'athlete',dict(current['payload'],date=before['s2' if session=='s1' else 's1']['payload']['date']),current['revision'])
                data = self.payload(tx,session,'unconfirmed',disposition='swapped')
                data.update(original_intent=before[session],before_intent=before[session],after_intent=self.repo.intent(tx,'athlete',session),group_id='swap')
                result.append(self.repo.append(tx,'athlete','swap-'+session,data,None)['id'])
                if fail and index == 0:
                    raise RuntimeError('fault between swap writes')
            return result
        with self.db.transaction(self.lease) as tx:
            before = tx.collection_vector('athlete',{'session','outcome'})
            with self.assertRaises(RuntimeError):
                tx.command('swap','retry',{'pair':['s1','s2']},lambda:operation(tx,True))
            self.assertEqual(tx.collection_vector('athlete',{'session','outcome'}),before)
            self.assertEqual(tx.get('session','s1')['revision'],1)
            self.assertEqual(tx.connection.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],0)
        with self.db.transaction(self.lease) as tx:
            saved = tx.command('swap','retry',{'pair':['s1','s2']},lambda:operation(tx,False))
            self.assertEqual(saved,['swap-s1','swap-s2'])
        with self.db.transaction(self.lease) as tx:
            replay = tx.command('swap','retry',{'pair':['s1','s2']},lambda:self.fail('receipt replay must not rerun'))
            self.assertEqual(replay,saved)
            self.assertEqual(tx.get('session','s1')['payload']['date'],'2026-12-05')
            self.assertEqual(tx.get('session','s2')['payload']['date'],'2026-12-04')

    def test_reports_have_current_head_cas_and_preserve_null_zero_and_dates(self):
        first = {'date':'2026-12-04','comment':'Next-day subjective report','rpe':None,'session_id':'s1','fuel':{'status':'known','value':0,'unit':'grams_carbohydrate','basis':'total','provenance':{'source':'explicit_report'}}}
        with self.db.transaction(self.lease) as tx:
            self.repo.append_report(tx,'athlete','report-one',first,actor='human',recorded_at='2026-12-05T00:00:00Z')
            corrected = dict(first,rpe=5,supersedes_id='report-one')
            self.repo.append_report(tx,'athlete','report-two',corrected,expected_report_id='report-one',actor='human')
            with self.assertRaises(StorageError):
                self.repo.append_report(tx,'athlete','branch',corrected,expected_report_id='report-one',actor='human')
            self.assertIsNone(tx.get('report','branch'))
            head = self.repo.effective_report(tx,'athlete','report-one')
            self.assertEqual(head['id'],'report-two')
            self.assertEqual(head['payload']['fuel']['value'],0)
            self.assertIsNone(tx.get('report','report-one')['payload']['rpe'])
            self.assertEqual(head['payload']['date'],'2026-12-04')

    def test_history_bounds_cursor_drift_and_intent_history_survive_session_edit(self):
        for index in range(4):
            self.confirm('history-'+str(index),completion='unconfirmed')
        with self.db.read() as tx:
            first = self.repo.history(tx,'athlete','s1',limit=2)
            second = self.repo.history(tx,'athlete','s1',limit=2,cursor=first['next_cursor'])
            self.assertEqual(len({row['id'] for row in first['items']+second['items']}),4)
        with self.db.transaction(self.lease) as tx:
            tx.put('session','s1','athlete',dict(tx.get('session','s1')['payload'],duration_minutes=45),1)
        self.confirm('after-edit',completion='completed')
        with self.db.read() as tx:
            with self.assertRaises(StorageError):
                self.repo.history(tx,'athlete','s1',limit=2,cursor=first['next_cursor'])
            with self.assertRaises(StorageError):
                self.repo.history(tx,'athlete','s1',limit=201)
            event = self.repo.effective(tx,'athlete','s1')
            self.assertEqual(event['original_intent']['payload']['duration_minutes'],30)
            self.assertEqual(event['confirmation_intent']['payload']['duration_minutes'],45)
        with self.db.transaction(self.lease) as tx:
            with self.assertRaises(sqlite3.IntegrityError):
                tx.connection.execute('DELETE FROM training_outcome_intents')

    def test_component_unknown_bounds_and_cross_tenant_links_reject_without_effect(self):
        self.detail('unknown','activity',unknown=True)
        with self.assertRaises(StorageError):
            self.confirm('unknown-component',links=[{'activity_id':'activity','role':'component','exclusive':True,'detail_set_id':'unknown','source_session_index':0}])
        with self.assertRaises(StorageError):
            self.confirm('cross-tenant',links=[{'activity_id':'other-activity','role':'whole','exclusive':True}])
        with self.db.read() as tx:
            self.assertEqual(tx.count('outcome','athlete'),0)
            self.assertEqual(self.repo.active_links(tx,'other-athlete',activity_ids=['activity']),[])

    def test_reconciliation_beyond_first_page_is_not_missed_by_append(self):
        with self.db.transaction(self.lease) as tx:
            tx.connection.executemany('INSERT INTO training_reconciliation_issues VALUES(?,?,?,?,?,?,?,0)', [('issue-'+str(index).zfill(3),'athlete','outcome','old-'+str(index),'s2' if index==250 else 'unrelated','unknown_intent_reference','{}') for index in range(251)])
            self.assertTrue(self.repo.has_reconciliation_issues(tx,'athlete',session_id='s2'))
            page = self.repo.reconciliation_issue_page(tx,'athlete')
            self.assertEqual((len(page['items']),page['total']),(200,251))
            rest = self.repo.reconciliation_issue_page(tx,'athlete',cursor=page['next_cursor'])
            self.assertEqual(len(rest['items']),51)
            with self.assertRaises(StorageError):
                self.repo.reconciliation_issues(tx,'athlete')
            data = self.payload(tx,'s2')
            with self.assertRaises(StorageError):
                self.repo.append(tx,'athlete','blocked',data,None)
            self.assertIsNone(tx.get('outcome','blocked'))

    def test_migration_preserves_legacy_branches_unknown_intent_and_known_chain(self):
        from multisport_coach.storage.coaching_repository import CoachingRepository
        from multisport_coach.coaching_contracts import ModePolicy, seal_snapshot
        self.assertEqual([digest(list(value)) for _,value in MIGRATIONS[:3]],['71e880692c9804183dc1fea66b3203ea78fd12dbdc570f59a33fd49856c9ef31','c8dcb20e43eee94f09891333307cd70ccf55439787bbec88a93b608a63b39759','7aead14e2d63f8562b43f3e3c99311a43f608fd837c6a5fe9eef7cee781ef559'])
        old = Database(Path(self.temp.name)/'m4.sqlite')
        old.initialize(MIGRATIONS[:3])
        with closing(sqlite3.connect(old.path,isolation_level=None)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('BEGIN')
            tx = Transaction(connection)
            for session in ('known','unknown','branched'):
                record = tx.put('session',session,'legacy-athlete',{'plan_id':'legacy','sport':'running','date':'2026-12-01','instructions':'Preserved source'},0)
            intent = {'session_id':'known','revision':1,'payload':tx.get('session','known')['payload'],'content_hash':digest(tx.get('session','known')['payload'])}
            base = {'session_id':'known','completion':'unconfirmed','disposition':'scheduled','activity_ids':[],'report_ids':[],'original_intent':intent,'confirmation_intent':intent}
            tx.put('outcome','z-known-root','legacy-athlete',base,0)
            tx.put('outcome','a-known-leaf','legacy-athlete',dict(base,completion='completed',supersedes_id='z-known-root'),0)
            tx.put('outcome','unknown-event','legacy-athlete',dict(base,session_id='unknown',original_intent=None,confirmation_intent=None),0)
            for event,parent in (('branch-root',None),('branch-a','branch-root'),('branch-b','branch-root')):
                tx.put('outcome',event,'legacy-athlete',{'session_id':'branched','completion':'unconfirmed','disposition':'scheduled','activity_ids':[],'report_ids':[],'supersedes_id':parent},0)
            for report,parent in (('report-root',None),('report-a','report-root'),('report-b','report-root'),('z-report-root',None),('a-report-leaf','z-report-root'),('missing','absent'),('missing-child','missing')):
                tx.put('report',report,'legacy-athlete',{'date':'2026-12-01','comment':report,'supersedes_id':parent},0)
            tx.alias('legacy-session','old','session','known')
            tx.command('legacy','receipt',{},lambda:{'preserved':True})
            tx.enqueue_projection('legacy',{'session:known':1},{'preserved':True})
            repo = CoachingRepository(old)
            repo.configure_policy(tx,daily_limit=2,run_limit=2)
            snapshot = seal_snapshot({'schema_version':1,'installation_id':'local','athlete_id':'legacy-athlete','as_of':'2026-12-03T12:00:00Z','local_date':'2026-12-03','timezone':'UTC','mode':'advanced','versions':{key:'fixture-1' for key in ('compiler','prompt','review_schema','validator','model_policy')},'provider_identity':{'provider':'openai','model':'synthetic','config_hash':'fixture','policy_version':'fixture'},'question':'Preserve old review','dependencies':{},'mandatory':{},'optional':{},'selection':{},'coverage':{},'uncertainties':[],'budget':dict(ModePolicy.for_mode('advanced').to_dict(),input_chars=0,input_bytes=0,estimated_input_tokens=0)})
            repo.save_snapshot(tx,snapshot)
            job = repo.admit(tx,athlete_id='legacy-athlete',operation='coaching_review',question=snapshot['question'],snapshot_id=snapshot['snapshot_id'],origin='interactive',deadline=time.time()+600,run_id='old-run')
            connection.execute("INSERT INTO coaching_attempts(attempt_id,installation_id,athlete_id,job_id,attempt_no,request_key,dispatch_token,writer_owner,writer_fence,phase,budget_state,utc_day,run_id,reserved_at,validation_status) VALUES('old-attempt','local','legacy-athlete',?,1,'old-request','old-private-token','old-owner',7,'validated','spent','2026-12-03','old-run',0,'valid')",(job['job_id'],))
            old_review = {'schema_version':1,'summary':'Preserved synthetic review','trajectory':'insufficient_evidence','uncertainties':[],'changes':[],'rationale':[]}
            connection.execute('INSERT INTO coaching_reviews VALUES(?,?,?,?,?,?,?)',('old-review','local','legacy-athlete','old-attempt',snapshot['snapshot_id'],canonical(old_review),0))
            connection.execute("INSERT INTO coaching_validations VALUES('old-validation','local','legacy-athlete','old-attempt','fixture','valid','old-review',NULL,NULL,0)")
            connection.execute("UPDATE coaching_jobs SET state='succeeded',last_attempt_id='old-attempt',successful_review_id='old-review' WHERE job_id=?",(job['job_id'],))
            connection.execute("INSERT INTO workspace_owner VALUES(1,'old-owner',7,0)")
            connection.commit()
            before = {name:[tuple(row) for row in connection.execute('SELECT * FROM '+name)] for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='schema_migrations'")}
        old.initialize()
        old.initialize()
        with old.read() as tx:
            for table,rows in before.items():
                self.assertEqual([tuple(row) for row in tx.connection.execute('SELECT * FROM '+table)],rows,table)
            repository = TrainingRepository(old)
            self.assertEqual(repository.effective(tx,'legacy-athlete','known')['id'],'a-known-leaf')
            self.assertEqual(repository.effective(tx,'legacy-athlete','known')['confirmation_intent'],intent)
            self.assertIsNone(repository.effective(tx,'legacy-athlete','unknown')['original_intent'])
            self.assertIsNone(repository.effective(tx,'legacy-athlete','branched'))
            self.assertTrue(repository.has_reconciliation_issues(tx,'legacy-athlete',session_id='branched'))
            self.assertTrue(repository.has_reconciliation_issues(tx,'legacy-athlete',session_id='unknown'))
            self.assertIsNone(repository.effective_report(tx,'legacy-athlete','report-root'))
            self.assertIsNone(repository.effective_report(tx,'legacy-athlete','missing-child'))
            self.assertEqual(repository.effective_report(tx,'legacy-athlete','z-report-root')['id'],'a-report-leaf')
            ordered = repository.history(tx,'legacy-athlete','known',limit=1)
            self.assertEqual(ordered['order_basis'],'supersession_sequence')
            self.assertFalse(ordered['chronology_unknown'])
            self.assertEqual(ordered['items'][0]['id'],'a-known-leaf')
            older = repository.history(tx,'legacy-athlete','known',limit=1,cursor=ordered['next_cursor'])
            self.assertEqual(older['items'][0]['id'],'z-known-root')
            unresolved = repository.history(tx,'legacy-athlete','branched')
            self.assertEqual(unresolved['order_basis'],'unresolved_storage_order')
            self.assertTrue(unresolved['chronology_unknown'])
            reports = repository.report_history(tx,'legacy-athlete','z-report-root',limit=1)
            self.assertEqual(reports['items'][0]['id'],'a-report-leaf')
            self.assertEqual(reports['order_basis'],'supersession_sequence')
            self.assertEqual(repository.report_history(tx,'legacy-athlete','z-report-root',limit=1,cursor=reports['next_cursor'])['items'][0]['id'],'z-report-root')



if __name__ == '__main__':
    unittest.main()
