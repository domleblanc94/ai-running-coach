"""Saved longest-running observations share M5 source/relationship accounting."""
import unittest
from tests import test_m5_metrics as fixtures
from multisport_coach.application import CoachService
from multisport_coach.host_queries import weekly_summary, recent_activities


class WeeklyHostQueries(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ComparisonTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service=CoachService(self.fixture.db,self.fixture.lease,clock=lambda:'2026-03-29T12:00:00+00:00')
        self.principal=self.fixture.principal

    def value(self,weeks=8):
        return weekly_summary(self.service,self.principal,weeks)['value']

    def test_longest_distance_and_duration_are_separate_with_explicit_unknowns(self):
        self.fixture.activity('distance-longest',distance_m=10000,elapsed_duration_seconds=3000,timer_duration_seconds=2900,moving_duration_seconds=2800)
        self.fixture.activity('duration-longest',distance_m=8000,elapsed_duration_seconds=4000)
        self.fixture.activity('bike',sport='cycling',distance_m=100000,elapsed_duration_seconds=20000)
        self.fixture.activity('excluded',source='legacy',distance_m=999999,elapsed_duration_seconds=999999)
        value=self.value()
        self.assertEqual(len(value['week_summaries']),8)
        week=value['week_summaries'][-1]
        self.assertEqual(week['longest_run']['activity_id'],'distance-longest')
        self.assertEqual(week['longest_run']['distance_m'],10000)
        self.assertEqual(week['longest_run']['moving_seconds'],2800)
        self.assertEqual(week['longest_run_by_elapsed']['activity_id'],'duration-longest')
        self.assertIsNone(week['longest_run_by_elapsed']['timer_seconds'])
        self.assertEqual(week['running_candidate_count'],2)
        self.assertTrue(week['longest_run']['comparison_complete'])
        self.assertEqual(value['week_summaries'][0]['observation_availability'],'no_eligible_records')
        self.assertIsNone(value['week_summaries'][0]['longest_run'])

    def test_missing_distance_prevents_complete_longest_claim_and_never_becomes_zero(self):
        self.fixture.activity('known',distance_m=0,elapsed_duration_seconds=0)
        self.fixture.activity('unknown',distance_m=None,elapsed_duration_seconds=5000)
        self.fixture.activity('all-unknown-prior',start_time='2026-03-18T12:00:00Z',distance_m=None)
        value=self.value(12)
        self.assertEqual(len(value['week_summaries']),12)
        week=value['week_summaries'][-1]
        self.assertEqual(week['longest_run']['distance_m'],0)
        self.assertFalse(week['longest_run']['comparison_complete'])
        self.assertEqual(week['longest_run']['unknown_candidate_count'],1)
        self.assertEqual(week['longest_run_by_elapsed']['activity_id'],'unknown')
        self.assertIsNone(week['longest_run_by_elapsed']['distance_m'])
        prior=value['week_summaries'][-2]
        self.assertEqual(prior['availability'],'partial')
        self.assertIsNone(prior['longest_run'])
        self.assertIsNone(prior['longest_run_by_elapsed'])

    def test_multisport_parent_and_canonical_run_child_are_counted_once(self):
        self.fixture.activity('parent',sport='triathlon',distance_m=45000,elapsed_duration_seconds=9000)
        self.fixture.activity('child',sport='running',distance_m=5000,elapsed_duration_seconds=2000)
        legs=[{'kind':'leg','source_session_index':0,'sport':'cycling','distance_m':40000,'duration_seconds':7000},
              {'kind':'leg','source_session_index':1,'sport':'running','distance_m':5000,'duration_seconds':2000}]
        self.fixture.detail('parent','parent-detail',legs)
        with self.fixture.db.transaction(self.fixture.lease) as tx:
            tx.connection.execute('INSERT INTO activity_relationships VALUES(?,?,?,?,?)',('parent','child','leg',0,'parent-detail'))
        week=self.value()['week_summaries'][-1]
        self.assertEqual(week['running_candidate_count'],1)
        self.assertEqual(week['longest_run']['activity_id'],'parent')
        self.assertEqual(week['longest_run']['observation_scope'],'recorded_running_partition')
        self.assertEqual(week['longest_run']['distance_m'],5000)
        self.assertEqual(week['longest_run']['elapsed_seconds'],2000)
        self.fixture.detail('parent','partial-detail',legs,complete=False)
        partial=self.value()['week_summaries'][-1]
        self.assertEqual(partial['running_candidate_count'],1)
        self.assertIsNone(partial['longest_run'])
        self.assertEqual(partial['availability'],'partial')


    def test_recent_activity_uses_chronology_not_opaque_ids_and_stable_keysets(self):
        self.fixture.activity('z-old',start_time='2026-03-23T10:00:00Z')
        self.fixture.activity('a-newest',start_time='2026-03-28T10:00:00Z')
        self.fixture.activity('m-same',start_time='2026-03-28T11:00:00+01:00')
        self.fixture.activity('b-middle',start_time='2026-03-26T10:00:00Z')
        self.fixture.activity('unknown',start_time=None)
        self.fixture.activity('excluded',source='legacy',start_time='2026-03-29T11:00:00Z')
        self.fixture.put('activity','other-tenant',{'source':'garmin_personal','account_scope':'bound','start_time':'2026-03-29T11:00:00Z'},athlete='outsider')
        identities=[]
        cursor=None
        while True:
            page=recent_activities(self.service,self.principal,limit=2,cursor=cursor,days=14)['value']
            identities.extend(row['id'] for row in page['items'])
            cursor=page['next_cursor']
            if cursor is None:
                break
        self.assertEqual(identities,['a-newest','m-same','b-middle','z-old','unknown'])
        self.assertEqual(len(identities),len(set(identities)))
        self.assertEqual(page['items'][-1]['timestamp_state'],'unknown')
        first=recent_activities(self.service,self.principal,limit=2,days=14)['value']
        from multisport_coach.domain import DomainError
        with self.assertRaises(DomainError):
            recent_activities(self.service,self.principal,limit=2,days=14,cursor=dict(first['next_cursor'],athlete_id='outsider'))
        self.fixture.activity('changed',start_time='2026-03-29T09:00:00Z')
        with self.assertRaises(DomainError) as caught:
            recent_activities(self.service,self.principal,limit=2,days=14,cursor=first['next_cursor'])
        self.assertEqual(caught.exception.code,'stale_revision')


if __name__=='__main__':
    unittest.main()
