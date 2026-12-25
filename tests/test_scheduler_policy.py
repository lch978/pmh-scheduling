"""Regression tests for the approved monthly scheduling policy (no database)."""
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scheduler


def surgeon(sid, levels, **extra):
    return {"id": sid, "name": f"Surgeon {sid}", "call_levels": levels,
            "team": f"Team {sid % 3}", "nlth": False, **extra}


def solve(days, surgeons, fixed=None, availability=None, config=None, caps=None, previous=None, holidays=None, **extra):
    # Disable ordinary soft preferences to isolate the rule under test.
    settings = {"max_weekend_calls": "31", "no_call_hard": "1",
                "min_calls_nlth": "0", "fairness_hard_cap_range": "1",
                "scheduling_soft_rules": [
                    {"id": key, "enabled": False, "priority": 3, "weight": 1}
                    for key in ("fairness", "primary_avoidance", "no_call", "spacing", "weekend_balance",
                                "consecutive_weekends", "team_days", "team_weekends", "urology_weekends",
                                "minimum_urology", "minimum_nlth")
                ]}
    settings.update(config or {})
    maximums = {"1": 31, "2": 31, "3": 31, "4": 31, "l2g1_1a": 31,
                "l2g1_1a_total": 31, "urology_min": 0, "urology_max": 31,
                "l2g4_max_2b": 31, "l2g4_max_3": 31, "level34_max_3": 31, "level34_max_4": 31}
    maximums.update(caps or {})
    return scheduler.solve_schedule_or_tools(
        days, surgeons, prev_schedule=previous or {}, public_holidays=holidays or set(),
        preassignments=fixed or {}, time_limit_seconds=3, config_override=settings,
        max_calls_override=maximums, availability_override=availability or {},
        team_day_prefs_override={}, num_search_workers=1, **extra,
    )[0]


class ApprovedSchedulerPolicyTests(unittest.TestCase):
    def test_locked_levels_keep_all_assignments_and_vacancies_while_open_level_changes(self):
        days = ["2026-06-01", "2026-06-04", "2026-06-07"]
        people = [surgeon(1, "1A"), surgeon(2, "1B"), surgeon(3, "3"), surgeon(4, "4")]
        fixed = {day: {"1A": 1, "1B": 2, "2A": -1, "2B": -1, "Urology": -1, "4": -1} for day in days}
        fixed[days[1]]["4"] = 4
        result = solve(days, people, fixed=fixed)
        for day in days:
            self.assertEqual(result[day]["3"], "Surgeon 3")
            for level, sid in fixed[day].items():
                self.assertEqual(result[day][level], None if sid == -1 else f"Surgeon {sid}")

    def test_sole_unavailable_candidate_is_never_automatically_assigned(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1A")], availability={1: [{"date": day, "request_type": "unavailable"}]})
        self.assertNotIn("errors", result)
        self.assertIsNone(result[day]["1A"])
        self.assertEqual(result["__report__"]["uncovered_required_slots"], 5)

    def test_study_leave_remains_hard_in_soft_no_call_mode(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1A")], config={"no_call_hard": "0"},
                       availability={1: [{"date": day, "request_type": "study_leave"}]})
        self.assertIsNone(result[day]["1A"])

    def test_following_month_leave_derives_preceding_day_no_call(self):
        day = "2026-06-30"
        result = solve([day], [surgeon(1, "1A")],
                       availability={1: [{"date": "2026-07-01", "request_type": "study_leave"}]})
        self.assertIsNone(result[day]["1A"])

    def test_removed_auto_no_call_is_respected_during_generation(self):
        day = "2026-06-30"
        for kind in ("unavailable", "study_leave"):
            leave = {"date": "2026-07-01", "request_type": kind, "skip_pre_leave_no_call": True}
            result = solve([day], [surgeon(1, "1A")], availability={1: [leave]})
            self.assertEqual(result[day]["1A"], "Surgeon 1")
            self.assertEqual(result["__report__"]["summary"]["hard_violations"], 0)

    def test_fixed_assignments_override_leave_rest_eligibility_and_caps(self):
        days = ["2026-06-01", "2026-06-02"]
        fixed = {day: {"1A": 1, "4": 1} for day in days}
        result = solve(days, [surgeon(1, "3")], fixed=fixed, caps={"3": 0},
                       availability={1: [{"date": day, "request_type": "unavailable"} for day in days]})
        self.assertNotIn("errors", result)
        for day in days:
            self.assertEqual(result[day]["1A"], "Surgeon 1")
            self.assertEqual(result[day]["4"], "Surgeon 1")
            self.assertIsNone(result[day]["3"])
        self.assertTrue(result["__report__"]["fixed_overrides_preserved"])

    def test_previous_month_rest_does_not_keep_last_candidate(self):
        result = solve(["2026-06-01"], [surgeon(1, "1A")],
                       previous={"2026-05-31": {"1A": "Surgeon 1"}})
        self.assertIsNone(result["2026-06-01"]["1A"])

    def test_rest_uses_calendar_distance_not_list_position(self):
        days = ["2026-06-01", "2026-06-04"]
        result = solve(days, [surgeon(1, "1A")])
        self.assertEqual([result[day]["1A"] for day in days], ["Surgeon 1", "Surgeon 1"])

    def test_maximum_group2_setting_applies(self):
        days = ["2026-06-01", "2026-06-04"]
        result = solve(days, [surgeon(1, "2A,2B")], caps={"2": 1})
        self.assertEqual(sum(result[day]["2A"] is not None for day in days), 1)

    def test_fixed_excess_does_not_allow_extra_automatic_call(self):
        days = ["2026-06-01", "2026-06-04", "2026-06-08"]
        result = solve(days, [surgeon(1, "1A")], caps={"1": 1},
                       fixed={days[0]: {"1A": 1}, days[1]: {"1A": 1}})
        self.assertEqual(result[days[0]]["1A"], "Surgeon 1")
        self.assertEqual(result[days[1]]["1A"], "Surgeon 1")
        self.assertIsNone(result[days[2]]["1A"])

    def test_urology_mirror_fills_two_duties_with_one_call_day(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1A"), surgeon(2, "Urology")], caps={"1": 1},
                       fixed={day: {"Urology": 2}})
        self.assertEqual(result[day]["1A"], "Surgeon 1")
        self.assertEqual(result[day]["1B"], "Surgeon 1")
        self.assertEqual(result["__report__"]["uncovered_required_slots"], 3)

    def test_urology_does_not_overwrite_explicit_distinct_1b(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1A"), surgeon(2, "1B"), surgeon(3, "Urology")],
                       fixed={day: {"1A": 1, "1B": 2, "Urology": 3}})
        self.assertEqual(result[day]["1B"], "Surgeon 2")

    def test_exceptional_primary_requires_separate_qualified_1b(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "2A"), surgeon(2, "Urology")], fixed={day: {"Urology": 2}})
        self.assertIsNone(result[day]["1A"])
        result = solve([day], [surgeon(1, "2A"), surgeon(2, "1B")])
        self.assertEqual(result[day]["1A"], "Surgeon 1")
        self.assertEqual(result[day]["1B"], "Surgeon 2")

    def test_automatic_supervised_2a_needs_qualified_supervisor(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "2A"), surgeon(2, "4")], fixed={day: {"2B": 2}})
        self.assertIsNone(result[day]["2A"])
        result = solve([day], [surgeon(1, "2A"), surgeon(2, "2B")])
        self.assertEqual(result[day]["2A"], "Surgeon 1")
        self.assertEqual(result[day]["2B"], "Surgeon 2")

    def test_conditional_supervisor_does_not_gain_coverage_reward(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "2A"), surgeon(2, "2A,2B"), surgeon(3, "2B")])
        self.assertEqual(result[day]["2A"], "Surgeon 2")
        self.assertIsNone(result[day]["2B"])

    def test_dual34_different_surgeons_cannot_fill_both_roles(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "3,4"), surgeon(2, "3,4")])
        self.assertEqual(sum(result[day][role] is not None for role in ("3", "4")), 1)
        fixed = {day: {"3": 1, "4": 2}}
        result = solve([day], [surgeon(1, "3,4"), surgeon(2, "3,4")], fixed=fixed)
        self.assertEqual(result[day]["3"], "Surgeon 1")
        self.assertEqual(result[day]["4"], "Surgeon 2")

    def test_weekday_optional_urology_has_no_coverage_bonus(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "Urology")])
        self.assertIsNone(result[day]["Urology"])

    def test_minimum_targets_are_soft(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "Urology")], caps={"urology_min": 20, "urology_max": 0})
        self.assertNotIn("errors", result)
        self.assertIsNone(result[day]["Urology"])

    def test_nlth_month_end_checks_next_calendar_date(self):
        day = "2026-10-31"  # Saturday, followed by Sunday in the next month.
        result = solve([day], [surgeon(1, "1A", nlth=True)])
        self.assertEqual(result[day]["1A"], "Surgeon 1")

    def test_public_holiday_counts_toward_weekend_cap(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1A")], holidays={day}, config={"max_weekend_calls": "0"})
        self.assertIsNone(result[day]["1A"])

    def test_fairness_never_forces_clinical_gap(self):
        days = ["2026-06-01", "2026-06-04", "2026-06-08"]
        leave = {2: [{"date": day, "request_type": "unavailable"} for day in days]}
        config = {"scheduling_soft_rules": [{"id": "fairness", "enabled": True, "priority": 1, "weight": 1}]}
        result = solve(days, [surgeon(1, "1A"), surgeon(2, "1A")], config=config, availability=leave)
        self.assertEqual([result[day]["1A"] for day in days], ["Surgeon 1"] * 3)
        self.assertEqual(result["__report__"]["fairness_target_status"], "proven_impossible_at_this_priority")
        self.assertTrue(result["__report__"]["coverage_proven_optimal"])

    def test_dual_primary_can_use_urology_only_mirror_exception(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1A,1B,Urology"), surgeon(2, "Urology")],
                       fixed={day: {"Urology": 2}})
        self.assertEqual(result[day]["1A"], "Surgeon 1")
        self.assertEqual(result[day]["1B"], "Surgeon 1")
        self.assertEqual(result["__report__"]["summary"]["hard_violations"], 0)

    def test_1b_urology_pair_counts_as_one_actual_call_day(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1B,Urology")], caps={"1": 1})
        self.assertEqual(result[day]["1B"], "Surgeon 1")
        self.assertEqual(result[day]["Urology"], "Surgeon 1")
        cohort = next(c for c in result["__report__"]["cohorts"] if c["id"] == "G1")
        self.assertEqual(cohort["members"][0]["raw"], 1)

    def test_exceptional_1a_load_stays_in_g2a(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "2A"), surgeon(2, "1B")], fixed={day: {"1A": 1}})
        cohorts = {c["id"]: c for c in result["__report__"]["cohorts"]}
        self.assertNotIn(1, [m["id"] for m in cohorts["G1"]["members"]])
        self.assertEqual(cohorts["G2A"]["members"][0]["raw"], 1)

    def test_subgroup_2b3_ban_covers_different_people(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "2A"), surgeon(2, "2B,3"), surgeon(3, "2B,3")],
                       fixed={day: {"2A": 1, "2B": 2}})
        self.assertIsNone(result[day]["3"])

    def test_successive_weekend_preference_uses_prior_month(self):
        day = "2026-06-06"
        rules = [{"id": "consecutive_weekends", "enabled": True, "priority": 1, "weight": 1},
                 {"id": "fairness", "enabled": False}, {"id": "primary_avoidance", "enabled": False},
                 {"id": "spacing", "enabled": False}, {"id": "weekend_balance", "enabled": False}]
        result = solve([day], [surgeon(1, "1A"), surgeon(2, "1A")],
                       config={"scheduling_soft_rules": rules}, previous={"2026-05-30": {"1A": 1}})
        self.assertEqual(result[day]["1A"], "Surgeon 2")

    def test_priority_reordering_changes_soft_tradeoff(self):
        day = "2026-06-01"
        people = [surgeon(1, "1A", manual_call_credit=-2), surgeon(2, "1A")]
        availability = {2: [{"date": day, "request_type": "no_call"}]}
        from scheduling_rules import SOFT_RULES
        rules = [dict(id=r["id"], enabled=False, priority=3, weight=1) for r in SOFT_RULES]
        for rule in rules:
            if rule["id"] == "fairness":
                rule.update(enabled=True, priority=1)
            elif rule["id"] == "no_call":
                rule.update(enabled=True, priority=2)
        result = solve([day], people, availability=availability,
                       config={"no_call_hard": "0", "scheduling_soft_rules": rules})
        self.assertEqual(result[day]["1A"], "Surgeon 2")
        for rule in rules:
            if rule["id"] == "fairness":
                rule["priority"] = 2
            elif rule["id"] == "no_call":
                rule["priority"] = 1
        result = solve([day], people, availability=availability,
                       config={"no_call_hard": "0", "scheduling_soft_rules": rules})
        self.assertEqual(result[day]["1A"], "Surgeon 1")
        self.assertEqual(result["__report__"]["uncovered_required_slots"], 4)

    def test_no_call_hard_rule_is_unaffected_by_soft_toggle(self):
        day = "2026-06-01"
        result = solve([day], [surgeon(1, "1A")],
                       availability={1: [{"date": day, "request_type": "no_call"}]})
        self.assertIsNone(result[day]["1A"])

    def test_fairness_threshold_override_is_effective(self):
        day = "2026-06-01"
        rules = [{"id": "fairness", "enabled": True, "priority": 1, "weight": 1, "threshold": 0}]
        result = solve([day], [surgeon(1, "1A"), surgeon(2, "1A")], config={"scheduling_soft_rules": rules})
        group = next(c for c in result["__report__"]["cohorts"] if c["id"] == "G1")
        self.assertEqual(group["target"], 0)
        self.assertEqual(result["__report__"]["fairness_target_status"], "proven_impossible_at_this_priority")

    def test_monthly_g2a_and_g2b_balance_independently(self):
        # Four 2A duties require A1=1, A2=1, independent B=2, supervisor S=2
        # to achieve equality within both pools. Equality across all four is
        # impossible: each supervised 2A duty also uses a G2B supervisor.
        days = ["2026-06-01", "2026-06-04", "2026-06-08", "2026-06-11"]
        people = [surgeon(1, "2A"), surgeon(2, "2A"), surgeon(3, "2A,2B"), surgeon(4, "2B")]
        result = solve(days, people, config={"scheduling_soft_rules": [
            {"id": "fairness", "enabled": True, "priority": 1, "weight": 1, "threshold": 0}
        ]})
        groups = {group["id"]: group for group in result["__report__"]["cohorts"]}
        self.assertEqual({m["id"]: m["raw"] for m in groups["G2A"]["members"]}, {1: 1, 2: 1})
        self.assertEqual({m["id"]: m["raw"] for m in groups["G2B"]["members"]}, {3: 2, 4: 2})
        self.assertEqual(groups["G2A"]["range"], 0)
        self.assertEqual(groups["G2B"]["range"], 0)
        self.assertEqual(sum(result[day]["2A"] is not None for day in days), 4)
        self.assertEqual(result["__report__"]["fairness_target_status"], "met")
        # Moving a dual-qualified surgeon into G2B does not change duty eligibility.
        self.assertTrue(all(result[day]["2B"] != "Surgeon 3" for day in days))
        fairness_stage = next(stage for stage in result["__report__"]["stages"] if "fairness" in stage["rules"])
        self.assertEqual(fairness_stage["value"], 0)
        self.assertEqual(result["__report__"]["summary"]["hard_violations"], 0)

    def test_2b_plus_3_fairness_choice_changes_generation_and_report(self):
        # G3 can match the third caller's +1 credit by giving the duty to the
        # dual surgeon. G2B can match the unused supervisor by leaving them free.
        day = "2026-06-01"
        people = [surgeon(1, "2B,3"), surgeon(2, "3", manual_less_calls_credit=1), surgeon(3, "2B")]
        settings = {"scheduling_soft_rules": [
            {"id": "fairness", "enabled": True, "priority": 1, "weight": 1, "threshold": 0}]}
        for pool, chosen in (("G3", "Surgeon 1"), ("G2B", "Surgeon 2")):
            result = solve([day], people, config={**settings, "l2g4_balance_group": pool})
            self.assertEqual(result[day]["3"], chosen)
            groups = result["__report__"]["cohorts"]
            self.assertEqual([group["id"] for group in groups if any(m["id"] == 1 for m in group["members"])],
                             [pool])
            self.assertEqual(result["__report__"]["fairness_target_status"], "met")

    def test_2b_plus_3_balance_choice_preserves_group_and_role_caps(self):
        days = ["2026-06-01", "2026-06-04"]
        for caps, expected in (({"2": 0, "3": 1}, 1), ({"l2g4_max_3": 0}, 0)):
            result = solve(days, [surgeon(1, "2B,3")], config={"l2g4_balance_group": "G2B"}, caps=caps)
            self.assertEqual(sum(result[day]["3"] is not None for day in days), expected)
            self.assertEqual(result["__report__"]["summary"]["hard_violations"], 0)

    def test_split_fairness_preserves_group2_cap_for_both_pools(self):
        days = ["2026-06-01", "2026-06-04", "2026-06-08", "2026-06-11"]
        people = [surgeon(1, "2A"), surgeon(2, "2A"), surgeon(3, "2A,2B"), surgeon(4, "2B")]
        result = solve(days, people, caps={"2": 1}, config={"scheduling_soft_rules": [
            {"id": "fairness", "enabled": True, "priority": 1, "weight": 1}
        ]})
        groups = {group["id"]: group for group in result["__report__"]["cohorts"]}
        for name in ("G2A", "G2B"):
            self.assertTrue(all(member["raw"] <= 1 for member in groups[name]["members"]))
        # One supervised duty and one independent duty exhaust the G2B caps.
        self.assertEqual(sum(result[day]["2A"] is not None for day in days), 2)
        self.assertEqual(result["__report__"]["summary"]["hard_violations"], 0)

    def test_split_g2a_fairness_keeps_signed_manual_credit(self):
        days = ["2026-06-01", "2026-06-04", "2026-06-08", "2026-06-11"]
        people = [surgeon(1, "2A", manual_call_credit=-2), surgeon(2, "2A"),
                  surgeon(3, "2A,2B"), surgeon(4, "2B")]
        result = solve(days, people, config={"scheduling_soft_rules": [
            {"id": "fairness", "enabled": True, "priority": 1, "weight": 1, "threshold": 0}
        ]})
        groups = {group["id"]: group for group in result["__report__"]["cohorts"]}
        g2a = {member["id"]: member for member in groups["G2A"]["members"]}
        self.assertEqual(g2a[1]["raw"], 0)
        self.assertEqual(g2a[1]["credit"], 2)
        self.assertEqual(g2a[2]["raw"], 2)
        self.assertEqual([member["adjusted"] for member in groups["G2A"]["members"]], [2, 2])
        self.assertEqual(groups["G2B"]["range"], 0)
        self.assertEqual(sum(result[day]["2A"] is not None for day in days), 4)

    def test_weekend_balance_uses_the_same_separate_g2_pools(self):
        days = ["2026-06-06", "2026-06-13", "2026-06-20", "2026-06-27"]
        people = [surgeon(1, "2A"), surgeon(2, "2A"), surgeon(3, "2A,2B"), surgeon(4, "2B")]
        from scheduling_rules import SOFT_RULES
        rules = [dict(id=rule["id"], enabled=rule["id"] == "weekend_balance", priority=1, weight=1)
                 for rule in SOFT_RULES]
        result = solve(days, people, config={"scheduling_soft_rules": rules})
        groups = {group["id"]: group for group in result["__report__"]["cohorts"]}
        self.assertEqual({m["id"]: m["weekend_calls"] for m in groups["G2A"]["members"]}, {1: 1, 2: 1})
        self.assertEqual({m["id"]: m["weekend_calls"] for m in groups["G2B"]["members"]}, {3: 2, 4: 2})
        weekend_stage = next(stage for stage in result["__report__"]["stages"] if "weekend_balance" in stage["rules"])
        self.assertEqual(weekend_stage["value"], 0)
        self.assertEqual(groups["G2A"]["weekend_range"], 0)
        self.assertEqual(groups["G2B"]["weekend_range"], 0)

    def test_later_unknown_keeps_valid_schedule_without_claiming_optimality(self):
        day = "2026-06-01"
        original = scheduler.cp_model.CpSolver.Solve
        calls = [0]
        def stop_later_searches(instance, model, *args, **kwargs):
            calls[0] += 1
            if calls[0] > 1:
                instance.parameters.max_time_in_seconds = 0
            return original(instance, model, *args, **kwargs)
        with patch.object(scheduler.cp_model.CpSolver, "Solve", new=stop_later_searches):
            result = solve([day], [surgeon(1, "1A"), surgeon(2, "1A")],
                           config={"scheduling_soft_rules": [{"id": "fairness", "enabled": True}]})
        self.assertNotIn("errors", result)
        self.assertIsNotNone(result[day]["1A"])
        self.assertEqual(result["__report__"]["solver_status"], "FEASIBLE")
        self.assertFalse(result["__report__"]["optimization_proven_optimal"])
        later = result["__report__"]["stages"][1:]
        self.assertTrue(any(stage["status"] == "UNKNOWN" and stage["incumbent_from_earlier_stage"] for stage in later))

    def test_stream_deadline_includes_preparation_and_preserves_shorter_user_budget(self):
        day = "2026-06-01"
        with patch("time.monotonic", return_value=100.0):
            for deadline, expected in ((102.0, 2.0), (200.0, 3.0)):
                result = solve([day], [surgeon(1, "1A")], request_deadline=deadline)
                self.assertEqual(result["__report__"]["time_limit_seconds"], expected)
                self.assertEqual(result[day]["1A"], "Surgeon 1")

    def test_cancelled_before_solving_reports_cancellation(self):
        event = threading.Event()
        event.set()
        result = solve(["2026-06-01"], [surgeon(1, "1A")], cancel_event=event)
        self.assertIn("errors", result)
        self.assertEqual(result["__report__"]["stages"][0]["status"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()
