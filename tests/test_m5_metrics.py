"""Hand-calculated saved metrics, no network/provider or production data."""
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from multisport_coach.domain import Principal, DomainError
from multisport_coach.storage import Database
from multisport_coach.storage.training_repository import TrainingRepository
from multisport_coach.storage.ingestion_repository import IngestionRepository
from multisport_coach.training_metrics import TrainingMetrics, planned_measure, recorded_measure, aggregate_measures


class MeasureTests(unittest.TestCase):
    def test_legacy_miles_swim_metres_minutes_and_ambiguous_amounts(self):
        self.assertAlmostEqual(planned_measure({"sport": "running", "amount": "4 mi"}, "distance")["value"], 6437.376)
        self.assertEqual(planned_measure({"sport": "swimming", "amount": "1500 m"}, "distance")["value"], 1500)
        self.assertEqual(planned_measure({"sport": "cycling", "amount": "1.5 h"}, "duration")["value"], 5400)
        self.assertIsNone(planned_measure({"sport": "running", "amount": "5 or 8 km"}, "distance")["value"])

    def test_mixed_steps_known_subtotals_and_conflicting_whole_quantities(self):
        workout = {"steps": [{"duration": {"type": "time", "seconds": 600}}, {"duration": {"type": "distance", "metres": 400}}, {"duration": {"type": "time", "seconds": 90}}]}
        distance = planned_measure({"sport": "running", "workout": workout}, "distance")
        self.assertIsNone(distance["value"])
        self.assertEqual(distance["known_subtotal"], 400)
        self.assertEqual(planned_measure({"sport": "running", "workout": workout}, "duration")["known_subtotal"], 690)
        complete = {"steps": [{"duration": {"type": "time", "seconds": 600}}]}
        conflict = planned_measure({"sport": "running", "duration_minutes": 20, "workout": complete}, "duration")
        self.assertIsNone(conflict["known_subtotal"])
        self.assertTrue(conflict["diagnostics"])

    def test_zero_first_non_none_time_basis_and_load_never_invented(self):
        payload = {"source": "garmin_personal", "timer_duration_seconds": 0, "timer_duration_s": 999, "elapsed_duration_seconds": 100, "training_load": 0}
        self.assertEqual(recorded_measure(payload, "duration", "timer")["value"], 0)
        self.assertEqual(recorded_measure(payload, "duration", "elapsed")["value"], 100)
        self.assertIsNone(recorded_measure(payload, "duration", "moving")["value"])
        self.assertEqual(recorded_measure(payload, "garmin_load")["value"], 0)
        self.assertIsNone(planned_measure({"sport": "running", "duration_minutes": 20, "rpe": 5}, "garmin_load")["value"])
        self.assertFalse(planned_measure({"sport": "strength", "distance_m": 0}, "distance")["applicable"])
        result = aggregate_measures([planned_measure({"sport": "running", "workout": {"steps": [{"duration": {"type": "distance", "metres": 400}}, {"duration": {"type": "time", "seconds": 60}}]}}, "distance")], "metres")
        self.assertEqual(result["with_known_subtotal_count"], 1)
        self.assertEqual(result["incomplete_count"], 1)
        self.assertEqual(result["complete_count"], 0)


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "synthetic.sqlite")
        self.db.initialize()
        self.lease = self.db.acquire_lease("synthetic-metrics", ttl=3600)
        self.principal = Principal("local", "synthetic-human", "athlete-fictional")
        self.repo = TrainingRepository(self.db)
        self.metrics = TrainingMetrics(self.db, self.repo)
        self.spec = {"scope": "week", "from": "2026-03-23", "through": "2026-03-29"}
        with self.db.transaction(self.lease) as tx:
            tx.put("profile", "profile", self.principal.athlete_id, {"timezone": "Europe/London"}, 0)
            tx.put("plan", "plan", self.principal.athlete_id, {"active": True, "title": "Fictional", "goal_ids": [], "dependencies": {}}, 0)
            IngestionRepository(self.db).register_account(tx, self.principal.athlete_id, "synthetic-account", "garmin")

    def put(self, kind, identity, payload, athlete=None):
        with self.db.transaction(self.lease) as tx:
            old = tx.get(kind, identity)
            return tx.put(kind, identity, athlete or self.principal.athlete_id, payload, old["revision"] if old else 0)

    def session(self, identity, **values):
        return self.put("session", identity, {"plan_id": "plan", "date": "2026-03-25", "sport": "running", "distance_m": 5000, "instructions": "Fictional", **values})

    def activity(self, identity, **values):
        return self.put("activity", identity, {"source": "garmin_personal", "account_scope": "synthetic-account", "start_time": "2026-03-25T12:00:00Z", "sport": "running", "distance_m": 5000, **values})

    def confirm(self, session, links, completion="completed", **values):
        with self.db.transaction(self.lease) as tx:
            intent = self.repo.intent(tx, self.principal.athlete_id, session)
            return self.repo.append(tx, self.principal.athlete_id, "event-" + session,
                                    {"session_id": session, "completion": completion, "disposition": "scheduled", "links": links,
                                     "report_ids": [], "supersedes_id": None, "original_intent": intent, "before_intent": intent,
                                     "intent_at_event": intent, "confirmation_intent": intent, **values}, None)

    def detail(self, activity, identity, legs, *, complete=True, stream_source="garmin_personal"):
        with self.db.transaction(self.lease) as tx:
            observation = tx.get("activity", activity)
            legs = [{"kind": "parent", "index": 0, "availability": "available" if complete else "partial"}, *legs]
            metadata = {"activity_observation_revision": observation["revision"], "relationships": legs,
                        "source_identity": {"provider": "garmin", "account_scope": "synthetic-account", "source_activity_id": activity,
                                            "source": "garmin_personal", "metrics_source": "garmin_personal", "stream_source": stream_source},
                        "metadata": {"bucket_seconds": 30, "session_structure": "multisession_complete" if complete else "multisession_partial", "coverage": {"beta_blocker": not complete}}}
            tx.connection.execute("INSERT INTO detail_sets VALUES(?,?,?,?,?,?,?,?,?,?)", (identity, "synthetic-account", activity, observation["revision"], 1, "synthetic", identity, identity, json.dumps(metadata), 1))
            for index, leg in enumerate(legs):
                tx.connection.execute("INSERT INTO detail_relationships VALUES(?,?,?)", (identity, index, json.dumps(leg)))
            tx.connection.execute("INSERT INTO current_detail_sets VALUES(?,?,?) ON CONFLICT(account_id,activity_id) DO UPDATE SET detail_set_id=excluded.detail_set_id", ("synthetic-account", activity, identity))

    def test_active_plan_only_mixed_unit_totals_and_exact_miles_output(self):
        self.session("run", amount="4 mi", distance_m=None)
        self.session("swim", sport="swimming", amount="1500 m", distance_m=None)
        self.put("plan", "archived", {"active": False})
        self.session("old-overlap", plan_id="archived", distance_m=100000)
        self.activity("run-a", distance_m=6437.376)
        self.activity("swim-a", sport="swimming", distance_m=1500)
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertAlmostEqual(result["totals"]["planned"]["total"], 7.937376)
        self.assertAlmostEqual(result["totals"]["recorded"]["total"], 7.937376)
        self.assertEqual(result["counts"]["sessions"], 2)
        miles = self.metrics.comparison(self.principal, dict(self.spec, distance_unit="mi", sport="running"))
        self.assertAlmostEqual(miles["totals"]["recorded"]["total"], 4)

    def test_modified_crosssport_keeps_intent_running_recorded_cycling(self):
        self.session("run")
        self.activity("bike", sport="cycling", distance_m=20000)
        self.confirm("run", [{"activity_id": "bike", "role": "whole", "exclusive": True}], completion="modified", actual_sport="cycling")
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["by_sport"]["running"]["planned"]["total"], 5)
        self.assertIsNone(result["by_sport"]["running"]["confirmed"]["total"])
        self.assertEqual(result["by_sport"]["cycling"]["confirmed"]["total"], 20)

    def test_completion_without_recording_and_unconfirmed_are_not_fake_zero_or_skipped(self):
        self.session("no-recording")
        self.session("unconfirmed")
        self.confirm("no-recording", [])
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["counts"]["confirmed_sessions"], 1)
        self.assertEqual(result["counts"]["completion"]["unconfirmed"], 1)
        self.assertEqual(result["counts"]["completion"]["skipped"], 0)
        self.assertIsNone(result["totals"]["confirmed"]["known_subtotal"])
        self.assertEqual(result["totals"]["confirmed"]["incomplete_count"], 1)

    def test_pinned_confirmation_stays_old_after_observation_and_detail_refresh(self):
        self.session("run")
        self.activity("a", distance_m=1000)
        self.confirm("run", [{"activity_id": "a", "role": "whole", "exclusive": True}])
        self.activity("a", distance_m=2000)
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["totals"]["recorded"]["total"], 2)
        self.assertEqual(result["totals"]["confirmed"]["total"], 1)

    def test_multisession_parent_sport_legs_transitions_count_once_and_partial_known(self):
        self.activity("parent", sport="triathlon", distance_m=46000, elapsed_duration_seconds=10000)
        legs = [{"kind": "leg", "source_session_index": 0, "sport": "swimming", "distance_m": 1000, "duration_seconds": 1000},
                {"kind": "transition", "source_session_index": 1, "sport": "other", "distance_m": 0, "duration_seconds": 100},
                {"kind": "leg", "source_session_index": 2, "sport": "cycling", "distance_m": 40000, "duration_seconds": 7000},
                {"kind": "leg", "source_session_index": 3, "sport": "running", "distance_m": 5000, "duration_seconds": 1900}]
        self.detail("parent", "detail-parent", legs)
        distance = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(distance["totals"]["recorded"]["total"], 46)
        self.assertEqual(distance["by_sport"]["running"]["recorded"]["total"], 5)
        self.assertEqual(distance["counts"]["workout_groups"], 1)
        duration = self.metrics.comparison(self.principal, dict(self.spec, metric="duration"))
        self.assertEqual(duration["totals"]["recorded"]["total"], 10000)
        self.activity("parent", sport="triathlon", distance_m=None, elapsed_duration_seconds=None)
        self.detail("parent", "detail-partial", [dict(leg, distance_m=None) if leg["sport"] == "swimming" else leg for leg in legs])
        partial = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(partial["totals"]["recorded"]["known_subtotal"], 45)
        self.assertIsNone(partial["totals"]["recorded"]["total"])

    def test_naive_gmt_local_fallback_dst_and_timezone_week_edges(self):
        self.activity("fallback", start_time="2026-03-25T12:00:00", start_date="2026-03-25T12:00:00", distance_m=1000)
        self.activity("dst-next-day", start_time="2026-03-29T23:30:00Z", distance_m=2000)
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["totals"]["recorded"]["total"], 1)
        next_week = self.metrics.comparison(self.principal, dict(self.spec, **{"from": "2026-03-30", "through": "2026-04-05"}))
        self.assertEqual(next_week["totals"]["recorded"]["total"], 2)

    def test_source_and_tenant_filter_before_bounds_and_large_outside_history_not_loaded(self):
        self.session("s")
        self.activity("valid", distance_m=0, training_load=0)
        self.activity("valid-other", distance_m=1000)
        with self.db.transaction(self.lease) as tx:
            other = tx.get("activity", "valid-other")
            # Separate scoped fixture identity; no cross-tenant replacement.
            tx.put("activity", "other-tenant-record", "another-athlete", dict(other["payload"], distance_m=999999), 0)
            for index in range(25):
                tx.put("activity", "excluded-" + str(index), self.principal.athlete_id, {"source": "legacy", "account_scope": "bad", "start_date": "2026-03-25", "distance_m": 999}, 0)
                tx.put("activity", "old-" + str(index), self.principal.athlete_id, {"source": "garmin_personal", "account_scope": "synthetic-account", "start_date": "2010-01-01", "distance_m": 999}, 0)
        with patch("multisport_coach.training_metrics.MAX_ACTIVITIES", 2):
            result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["counts"]["excluded_source_records"], 25)
        self.assertEqual(result["counts"]["recordings"], 2)
        self.assertEqual(result["totals"]["recorded"]["total"], 1)

    def test_full_plan_rejects_oversized_dates_and_read_query_has_zero_writes_or_io(self):
        self.session("s")
        self.activity("a")
        with self.db.read() as tx:
            before = tx.vector()
        with patch("socket.socket.connect", side_effect=AssertionError("No network")), patch.object(self.db, "transaction", side_effect=AssertionError("Read cannot write")):
            self.metrics.comparison(self.principal, {"scope": "plan", "plan_id": "plan"})
        with self.db.read() as tx:
            self.assertEqual(tx.vector(), before)
        self.session("too-far", date="2027-04-01")
        with self.assertRaises(DomainError):
            self.metrics.comparison(self.principal, {"scope": "plan", "plan_id": "plan"})

    def test_shared_unallocated_and_athlete_fraction_totals_remain_distinct(self):
        self.session("first")
        self.session("second")
        self.activity("shared", distance_m=10000, elapsed_duration_seconds=3600)
        self.confirm("first", [{"activity_id": "shared", "role": "shared", "exclusive": False}])
        self.confirm("second", [{"activity_id": "shared", "role": "shared", "exclusive": False}])
        unallocated = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(unallocated["totals"]["recorded"]["total"], 10)
        self.assertIsNone(unallocated["totals"]["confirmed"]["known_subtotal"])
        self.assertEqual(unallocated["totals"]["confirmed"]["incomplete_count"], 2)
        self.assertEqual(unallocated["totals"]["confirmed"]["sources"], ["garmin_personal"])
        # Independent sessions/resources exercise explicit fraction allocation;
        # whole observations are still counted exactly once globally.
        self.session("fraction-first")
        self.session("fraction-second")
        self.activity("allocated", distance_m=10000)
        self.confirm("fraction-first", [{"activity_id": "allocated", "role": "shared", "exclusive": False, "allocation": {"fraction": .4}}])
        self.confirm("fraction-second", [{"activity_id": "allocated", "role": "shared", "exclusive": False, "allocation": {"fraction": .6}}])
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["totals"]["recorded"]["total"], 20)
        self.assertEqual(result["totals"]["confirmed"]["known_subtotal"], 10)
        self.assertIsNone(result["totals"]["confirmed"]["total"])
        self.assertIn("athlete_allocated_fraction_v1_derived_uncertain", result["totals"]["confirmed"]["bases"])
        self.assertIn("garmin_personal", result["totals"]["confirmed"]["sources"])
        self.assertIn("source_recorded_distance", result["totals"]["confirmed"]["derivation_bases"])

    def test_component_confirmation_keeps_immutable_detail_after_new_detail(self):
        self.session("run")
        self.activity("parent", sport="triathlon", distance_m=None)
        leg = {"kind": "leg", "source_session_index": 2, "sport": "cycling", "distance_m": 10000,
               "duration_seconds": 500, "timer_duration_seconds": 450, "start_elapsed_seconds": 0, "end_elapsed_seconds": 500, "availability": "available"}
        self.detail("parent", "old-detail", [leg])
        self.confirm("run", [{"activity_id": "parent", "role": "component", "exclusive": True, "detail_set_id": "old-detail", "source_session_index": 2}], completion="modified", actual_sport="cycling")
        self.detail("parent", "new-detail", [dict(leg, distance_m=20000)])
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["by_sport"]["cycling"]["recorded"]["total"], 20)
        self.assertEqual(result["by_sport"]["cycling"]["confirmed"]["total"], 10)

    def test_shared_component_without_athlete_allocation_is_not_full_leg(self):
        self.session("first")
        self.session("second")
        self.activity("parent", sport="triathlon", distance_m=None)
        leg = {"kind": "leg", "source_session_index": 0, "sport": "cycling", "distance_m": 10000, "duration_seconds": 500,
               "start_elapsed_seconds": 0, "end_elapsed_seconds": 500, "availability": "available"}
        self.detail("parent", "component-detail", [leg])
        link = {"activity_id": "parent", "role": "shared", "exclusive": False, "detail_set_id": "component-detail", "source_session_index": 0}
        self.confirm("first", [link])
        self.confirm("second", [link])
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["totals"]["recorded"]["total"], 10)
        self.assertIsNone(result["totals"]["confirmed"]["known_subtotal"])

    def test_explicit_component_range_does_not_copy_whole_leg(self):
        self.session("run")
        self.activity("parent", sport="triathlon", distance_m=None)
        leg = {"kind": "leg", "source_session_index": 0, "sport": "cycling", "distance_m": 10000, "duration_seconds": 500,
               "start_elapsed_seconds": 0, "end_elapsed_seconds": 500, "availability": "available"}
        self.detail("parent", "component-detail", [leg])
        self.confirm("run", [{"activity_id": "parent", "role": "component", "exclusive": True, "detail_set_id": "component-detail", "source_session_index": 0,
                              "elapsed_range": {"start_seconds": 100, "end_seconds": 200}}], completion="modified", actual_sport="cycling")
        distance = self.metrics.comparison(self.principal, self.spec)
        self.assertIsNone(distance["totals"]["confirmed"]["total"])
        elapsed = self.metrics.comparison(self.principal, dict(self.spec, metric="duration"))
        self.assertEqual(elapsed["totals"]["confirmed"]["total"], 100)
        self.assertEqual(elapsed["totals"]["confirmed"]["sources"], ["garmin_personal"])
        self.assertIn("recorded_immutable_component_elapsed", elapsed["totals"]["confirmed"]["derivation_bases"])
        timer = self.metrics.comparison(self.principal, dict(self.spec, metric="duration", time_basis="timer"))
        self.assertIsNone(timer["totals"]["confirmed"]["total"])

    def test_explicit_parent_and_canonical_children_are_not_counted_twice(self):
        self.activity("parent", sport="triathlon", distance_m=46000)
        self.detail("parent", "parent-detail", [])
        for identity, sport, distance in (("swim", "swimming", 1000), ("bike", "cycling", 40000), ("run", "running", 5000)):
            self.activity(identity, sport=sport, distance_m=distance)
            with self.db.transaction(self.lease) as tx:
                tx.connection.execute("INSERT INTO activity_relationships VALUES(?,?,?,?,?)", ("parent", identity, "leg", 0, "parent-detail"))
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["totals"]["recorded"]["total"], 46)
        self.assertEqual(result["by_sport"]["running"]["recorded"]["total"], 5)
        self.assertEqual(result["counts"]["recordings"], 4)
        self.assertEqual(result["counts"]["workout_groups"], 1)

    def test_link_outside_selected_plan_is_not_globally_unmatched(self):
        self.session("selected")
        self.put("plan", "archived", {"active": False})
        self.session("old-session", plan_id="archived")
        self.activity("linked", distance_m=1000)
        self.confirm("old-session", [{"activity_id": "linked", "role": "whole", "exclusive": True}])
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertIsNone(result["totals"]["unmatched"]["known_subtotal"])
        self.assertEqual(result["totals"]["linked_outside_selection"]["total"], 1)

    def test_partial_parent_all_present_values_known_is_still_incomplete(self):
        self.session("triathlon", sport="triathlon", distance_m=None)
        self.activity("parent", sport="triathlon", distance_m=None)
        self.detail("parent", "partial-one-leg", [{"kind": "leg", "source_session_index": 0, "sport": "running", "distance_m": 5000,
                                                    "duration_seconds": 1200, "start_elapsed_seconds": 0, "end_elapsed_seconds": 1200, "availability": "available"}], complete=False)
        self.confirm("triathlon", [{"activity_id": "parent", "role": "whole", "exclusive": True}])
        result = self.metrics.comparison(self.principal, self.spec)
        for name in ("recorded", "confirmed"):
            self.assertEqual(result["totals"][name]["known_subtotal"], 5)
            self.assertIsNone(result["totals"][name]["total"])
            self.assertEqual(result["totals"][name]["incomplete_count"], 1)
            self.assertIn("partition_coverage_incomplete", result["totals"][name]["diagnostics"])
            self.assertEqual(result["totals"][name]["sources"], ["garmin_personal"])
            self.assertIn("source_recorded_distance", result["totals"][name]["derivation_bases"])

    def test_more_than_lifetime_row_cap_outside_window_does_not_clip_exact_week(self):
        self.session("planned", amount="4 mi", distance_m=None)
        self.activity("recent", distance_m=2000)
        self.activity("measured-zero", distance_m=0)
        with self.db.transaction(self.lease) as tx:
            for index in range(10010):
                tx.put("activity", "historical-" + str(index), self.principal.athlete_id,
                       {"source": "garmin_personal", "account_scope": "synthetic-account", "sport": "running", "start_date": "2010-01-01", "distance_m": 999}, 0)
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["counts"]["recordings"], 2)
        self.assertEqual(result["totals"]["recorded"]["total"], 2)
        self.assertAlmostEqual(result["totals"]["planned"]["total"], 6.437376)
        self.assertFalse(result["coverage"]["truncated"])

    def test_scope_exceeding_activity_limit_fails_instead_of_partial_totals(self):
        for index in range(3):
            self.activity("eligible-" + str(index), distance_m=1000)
        with patch("multisport_coach.training_metrics.MAX_ACTIVITIES", 2):
            with self.assertRaises(DomainError) as caught:
                self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(caught.exception.code, "not_ready")
        self.assertEqual(caught.exception.details["reason"], "activity_limit")

    def test_unapproved_stream_detail_never_supplies_recorded_or_confirmed_components(self):
        self.session("s", sport="triathlon", distance_m=None)
        self.activity("parent", sport="triathlon", distance_m=10000)
        leg = {"kind": "leg", "source_session_index": 0, "sport": "running", "distance_m": 5000, "duration_seconds": 1000,
               "start_elapsed_seconds": 0, "end_elapsed_seconds": 1000, "availability": "available"}
        self.detail("parent", "unapproved-detail", [leg], stream_source="legacy_unapproved")
        self.confirm("s", [{"activity_id": "parent", "role": "whole", "exclusive": True}])
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["totals"]["recorded"]["total"], 10)
        self.assertEqual(result["totals"]["confirmed"]["total"], 10)
        self.assertNotIn("running", result["by_sport"])
        self.assertIn("detail_source_excluded", result["totals"]["recorded"]["diagnostics"])
        # Explicit fixed component selection also remains unknown; it cannot
        # borrow trusted parent totals or a different current detail version.
        self.session("component-session")
        self.activity("component-parent", sport="triathlon", distance_m=None)
        self.detail("component-parent", "unapproved-component", [leg], stream_source="legacy_unapproved")
        self.confirm("component-session", [{"activity_id": "component-parent", "role": "component", "exclusive": True,
                                             "detail_set_id": "unapproved-component", "source_session_index": 0}], completion="modified", actual_sport="running")
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertIsNone(result["by_sport"]["running"]["confirmed"]["known_subtotal"])

    def test_rejected_detail_retains_independently_trusted_canonical_child(self):
        self.activity("parent", sport="triathlon", distance_m=10000)
        self.detail("parent", "rejected-detail", [], stream_source="legacy_unapproved")
        self.activity("child", sport="running", distance_m=5000)
        with self.db.transaction(self.lease) as tx:
            tx.connection.execute("INSERT INTO activity_relationships VALUES(?,?,?,?,?)", ("parent", "child", "leg", 0, "rejected-detail"))
        result = self.metrics.comparison(self.principal, self.spec)
        self.assertEqual(result["totals"]["recorded"]["total"], 10)
        self.assertEqual(result["by_sport"]["running"]["recorded"]["known_subtotal"], 5)
        self.assertIn("detail_source_excluded", result["totals"]["recorded"]["diagnostics"])
        self.assertEqual(result["counts"]["workout_groups"], 1)

    def test_pinned_context_uses_old_observation_and_same_allocation_policy(self):
        self.session("s")
        self.activity("a", start_time="2010-01-01T12:00:00Z", distance_m=6000, elapsed_duration_seconds=1200, timer_duration_seconds=1000)
        self.confirm("s", [{"activity_id": "a", "role": "shared", "exclusive": False, "allocation": {"fraction": 0.5}}])
        self.activity("a", distance_m=10000, elapsed_duration_seconds=3000)
        with self.db.read() as tx:
            link = self.repo.active_links(tx, self.principal.athlete_id, session_ids=["s"])[0]
            saved = self.metrics.confirmed_link_context(tx, self.principal, link)
        self.assertEqual(saved["metrics"]["distance_m"]["value"], 3000)
        self.assertEqual(saved["metrics"]["elapsed_seconds"]["value"], 600)
        self.assertEqual(saved["metrics"]["timer_seconds"]["value"], 500)
        self.assertIsNone(saved["metrics"]["moving_seconds"]["value"])
        self.assertEqual(saved["activity_revision"], 1)
        self.assertEqual(saved["metrics"]["distance_m"]["sources"], ["garmin_personal"])
        self.assertIn("athlete_allocated_fraction", saved["metrics"]["distance_m"]["basis"])

    def test_weekly_context_reuses_chart_parent_accounting_in_existing_transaction(self):
        self.activity("parent", sport="triathlon", distance_m=46000, elapsed_duration_seconds=6000,
                      timer_duration_seconds=5500, elevation_gain_m=500, training_load=200)
        self.detail("parent", "parent-detail", [])
        for identity, sport, distance, elapsed in (("swim", "swimming", 1000, 1000), ("bike", "cycling", 40000, 3500), ("run", "running", 5000, 1500)):
            self.activity(identity, sport=sport, distance_m=distance, elapsed_duration_seconds=elapsed, training_load=100)
            with self.db.transaction(self.lease) as tx:
                tx.connection.execute("INSERT INTO activity_relationships VALUES(?,?,?,?,?)", ("parent", identity, "leg", 0, "parent-detail"))
        comparison = self.metrics.comparison(self.principal, self.spec)
        with self.db.read() as tx, patch.object(self.db, "read", side_effect=AssertionError("second snapshot")):
            weekly = self.metrics.weekly_context(tx, self.principal, self.spec["from"], self.spec["through"])
        overall = next(row for row in weekly if row["scope"] == "overall_workout")
        self.assertEqual(overall["activity_count"], 1)
        self.assertEqual(overall["metrics"]["distance_m"]["total"], comparison["totals"]["recorded"]["total"] * 1000)
        self.assertEqual(overall["metrics"]["elapsed_seconds"]["total"], 6000)
        self.assertEqual(overall["metrics"]["timer_seconds"]["total"], 5500)
        self.assertEqual(overall["metrics"]["ascent_m"]["total"], 500)
        self.assertEqual(overall["metrics"]["provider_load"]["total"], 200)
        self.assertIsNone(overall["metrics"]["moving_seconds"]["value"])
        run = next(row for row in weekly if row["sport"] == "running")
        self.assertEqual(run["metrics"]["distance_m"]["value"], comparison["by_sport"]["running"]["recorded"]["known_subtotal"] * 1000)
        self.assertIsNone(run["metrics"]["provider_load"]["value"])
        self.assertEqual(run["metrics"]["provider_load"]["unknown_count"], 1)


class PendingCoachingGateTests(unittest.TestCase):
    def setUp(self):
        from test_m4_review_worker import ReviewWorkerTests
        ReviewWorkerTests.setUp(self)

    def test_queued_m4_job_cannot_spend_after_unresolved_training_import(self):
        from test_m4_review_worker import ReviewWorkerTests
        job = ReviewWorkerTests.admit(self)
        with self.db.transaction(self.lease) as tx:
            before = tx.collection_vector(self.principal.athlete_id, {"outcome", "report"})
            tx.connection.execute("INSERT INTO training_reconciliation_issues VALUES(?,?,?,?,?,?,?,0)",
                                  ("legacy-fixture-issue", self.principal.athlete_id, "outcome", "legacy-fixture", None, "unknown_intent_reference", "{}"))
            self.assertEqual(tx.collection_vector(self.principal.athlete_id, {"outcome", "report"}), before)
        result = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(result["status"], "not_ready")
        self.assertEqual(result["code"], "training_history_reconciliation")
        self.assertEqual(self.transport.calls, [])
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)

    def test_obsolete_compiler_selection_cannot_spend_even_without_changed_clocks(self):
        from multisport_coach.coaching_contracts import seal_snapshot
        snapshot = self.compiler.compile(self.principal, "Review fictional history", provider_identity=self.provider.configuration.identity)
        snapshot["versions"]["compiler"] = "evidence-1"
        snapshot["selection"]["policy_version"] = "evidence-1"
        snapshot = seal_snapshot({k: v for k, v in snapshot.items() if k not in {"snapshot_id", "content_hash"}})
        with self.db.transaction(self.lease, now=self.now) as tx:
            self.repo.save_snapshot(tx, snapshot)
            job = self.repo.admit(tx, athlete_id=self.principal.athlete_id, operation="review", question=snapshot["question"],
                                  snapshot_id=snapshot["snapshot_id"], origin="interactive", deadline=self.now + 300,
                                  run_id="synthetic-old-policy", now=self.now)
        result = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(result["code"], "stale_compiler_policy")
        self.assertEqual(result["status"], "blocked_input")
        with self.db.read() as tx:
            saved_job = self.repo.get_job(tx, self.principal.athlete_id, job["job_id"])
            self.assertEqual(saved_job["state"], "blocked_input")
            self.assertEqual(saved_job["error_code"], "stale_compiler_policy")
        repeated = self.worker.process(self.principal, job["job_id"])
        self.assertEqual(repeated["status"], "blocked_input")
        self.assertEqual(repeated["code"], "stale_compiler_policy")
        self.assertEqual(self.transport.calls, [])
        with self.db.read() as tx:
            self.assertEqual(tx.connection.execute("SELECT COUNT(*) FROM coaching_attempts").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
