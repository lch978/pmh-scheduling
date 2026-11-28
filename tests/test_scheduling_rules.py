"""Policy tests use synthetic records and never import database helpers."""
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scheduling_rules as rules


def person(sid, levels, **extra):
    return {"id": sid, "name": f"Surgeon {sid}", "call_levels": levels,
            "team": "Team 1", "nlth": False, **extra}


PEOPLE = [
    person(1, "1A"), person(2, "1B"), person(3, "Urology"),
    person(4, "2A"), person(5, "2A,2B"), person(6, "2B"),
    person(7, "3"), person(8, "4"), person(9, "2B,3"), person(10, "2B,3"),
    person(11, "3,4"), person(12, "3,4"),
]
BASE_ROW = {"1A": 1, "1B": 2, "Urology": None, "2A": 5, "2B": None, "3": 7, "4": 8}


def report(schedule=None, *, people=None, config=None, **kwargs):
    schedule = schedule or {"2026-06-01": dict(BASE_ROW)}
    return rules.validate_schedule(
        schedule, people or PEOPLE, days=list(schedule),
        config={"max_weekend_calls": "10", "min_calls_nlth": "0", **(config or {})},
        max_calls_config=kwargs.pop("max_calls_config", {"1": 10, "2": 10, "3": 10, "4": 10, "urology_min": 0}),
        **kwargs,
    )


class DerivedRequestsTests(unittest.TestCase):
    def test_derives_before_both_leave_types_across_year_boundary(self):
        result = rules.derive_no_call_requests({"1": [
            {"date": date(2027, 1, 1), "request_type": "study_leave"},
            {"date": "2027-01-03", "request_type": "unavailable"},
        ]})
        derived = [item for item in result[1] if item.get("automatic")]
        self.assertEqual([item["date"] for item in derived], ["2026-12-31", "2027-01-02"])
        self.assertEqual(derived[0]["source_type"], "study_leave")

    def test_idempotent_and_preserves_explicit_no_call_identity(self):
        source = {1: [{"date": "2026-06-01", "request_type": "no_call", "id": 42},
                      {"date": "2026-06-02", "request_type": "unavailable"}]}
        first = rules.derive_no_call_requests(source)
        self.assertEqual(first, rules.derive_no_call_requests(first))
        self.assertEqual(first[1][0]["id"], 42)
        self.assertTrue(first[1][0]["derived_sources"])
        without_leave = rules.derive_no_call_requests({1: [first[1][0]]})
        self.assertEqual(without_leave[1], [{"date": "2026-06-01", "request_type": "no_call", "id": 42}])

    def test_removing_leave_removes_only_automatic_request(self):
        derived = rules.derive_no_call_requests({1: [{"date": "2026-06-02", "request_type": "unavailable"}]})
        result = rules.derive_no_call_requests({1: [item for item in derived[1] if item.get("automatic")]})
        self.assertEqual(result, {1: []})

    def test_multiple_leave_sources_make_one_derived_request(self):
        result = rules.derive_no_call_requests({1: [
            {"date": "2026-06-02", "request_type": "unavailable"},
            {"date": "2026-06-02", "request_type": "study_leave"},
        ]})
        derived = [item for item in result[1] if item.get("automatic")]
        self.assertEqual(len(derived), 1)
        self.assertEqual(len(derived[0]["sources"]), 2)


class CountingAndConfigurationTests(unittest.TestCase):
    def test_actual_day_counts_deduplicate_combined_duties(self):
        schedule = {"2026-06-01": {"1A": 1, "1B": 1, "Urology": 3},
                    "2026-06-04": {"1B": 2, "Urology": 2}}
        counts = rules.call_days_by_surgeon(schedule, PEOPLE)
        self.assertEqual(len(counts[1]), 1)
        self.assertEqual(len(counts[2]), 1)

    def test_exceptional_primary_counts_in_g2a_fairness_and_broad_g2_cap(self):
        groups = rules.cohort_memberships(PEOPLE)
        self.assertIn(4, [person["id"] for person in groups["G2"]])
        self.assertNotIn(4, [person["id"] for person in groups["G1"]])
        summary = rules.fairness_summary({"2026-06-01": {"1A": 4}}, PEOPLE, ["2026-06-01"])
        group = next(group for group in summary if group["id"] == "G2A")
        self.assertEqual(next(member for member in group["members"] if member["id"] == 4)["raw"], 1)

    def test_fairness_split_keeps_dual_2a_2b_with_supervisors(self):
        people = PEOPLE + [person(14, "2A", nlth=True), person(15, "2A,2B", nlth=True)]
        groups = rules.fairness_cohort_memberships(people)
        self.assertEqual(list(groups), ["G1", "G2A", "G2B", "G3", "G4"])
        self.assertEqual({surgeon["id"] for surgeon in groups["G2A"]}, {4})
        self.assertEqual({surgeon["id"] for surgeon in groups["G2B"]}, {5, 6})
        self.assertTrue({9, 10}.issubset({surgeon["id"] for surgeon in groups["G3"]}))
        self.assertTrue({11, 12}.issubset({surgeon["id"] for surgeon in groups["G4"]}))
        with_nlth = rules.fairness_cohort_memberships(people, include_nlth=True)
        self.assertEqual({surgeon["id"] for surgeon in with_nlth["G2A"]}, {4, 14})
        self.assertEqual({surgeon["id"] for surgeon in with_nlth["G2B"]}, {5, 6, 15})
        broad = rules.cohort_memberships(people)
        self.assertEqual(list(broad), ["G1", "G2", "G3", "G4"])
        self.assertEqual({surgeon["id"] for surgeon in broad["G2"]}, {4, 5, 6})
        self.assertEqual(set(rules.COHORT_LABELS), {"G1", "G2", "G3", "G4"})

    def test_split_fairness_keeps_signed_credits_and_exceptional_primary_workload(self):
        people = [person(4, "2A", manual_call_credit=-1), person(14, "2A"),
                  person(5, "2A,2B", manual_call_credit=1), person(6, "2B")]
        schedule = {"2026-06-01": {"1A": 4}, "2026-06-04": {"2A": 14},
                    "2026-06-07": {"2A": 5}, "2026-06-10": {"2B": 6}}
        availability = {4: [{"date": day, "request_type": "study_leave"}
                            for day in ("2026-06-07", "2026-06-10")]}
        summary = {group["id"]: group for group in rules.fairness_summary(
            schedule, people, list(schedule), availability, {"unavail_credit_days": "2"})}
        supervised = next(member for member in summary["G2A"]["members"] if member["id"] == 4)
        self.assertEqual((supervised["raw"], supervised["leave_credit"], supervised["manual_credit"],
                          supervised["adjusted"]), (1, 1, 1, 3))
        independent = next(member for member in summary["G2B"]["members"] if member["id"] == 5)
        self.assertEqual((independent["raw"], independent["manual_credit"], independent["adjusted"]), (1, -1, 0))
        self.assertEqual((summary["G2A"]["range"], summary["G2A"]["within_target"]), (2, False))
        self.assertEqual((summary["G2B"]["range"], summary["G2B"]["within_target"]), (1, True))
        self.assertEqual(summary["G1"]["members"], [])

    def test_each_split_fairness_group_uses_the_configured_target_independently(self):
        people = [person(4, "2A"), person(14, "2A"), person(5, "2A,2B"), person(6, "2B")]
        schedule = {"2026-06-01": {"2A": 4}, "2026-06-04": {"2A": 14},
                    "2026-06-07": {"2A": 5}}
        summary = {group["id"]: group for group in rules.fairness_summary(
            schedule, people, list(schedule), config={"fairness_hard_cap_range": "0"})}
        self.assertEqual((summary["G2A"]["range"], summary["G2A"]["target"], summary["G2A"]["within_target"]), (0, 0, True))
        self.assertEqual((summary["G2B"]["range"], summary["G2B"]["target"], summary["G2B"]["within_target"]), (1, 0, False))

    def test_dual34_is_g4_not_g3_and_nlth_excluded(self):
        people = [person(11, "3,4"), person(12, "3,4", nlth=True)]
        groups = rules.cohort_memberships(people)
        self.assertEqual(groups["G3"], [])
        self.assertEqual([item["id"] for item in groups["G4"]], [11])

    def test_credit_deduplicates_leave_dates_and_reverses_manual_sign(self):
        days = [f"2026-06-{day:02d}" for day in range(1, 8)]
        availability = {1: [{"date": day, "request_type": kind} for day in days
                            for kind in ("unavailable", "study_leave", "no_call")]}
        surgeon = person(1, "1A", manual_call_credit=-2)
        self.assertEqual(rules.leave_credit(surgeon, availability, days), 1)
        self.assertEqual(rules.fairness_credit(surgeon, availability, days), 3)
        surgeon["manual_call_credit"] = 2
        self.assertEqual(rules.fairness_credit(surgeon, availability, days), -1)

    def test_soft_rule_json_priority_weight_and_threshold(self):
        config = {"scheduling_soft_rules": json.dumps([
            {"id": "fairness", "priority": 2, "weight": 80, "threshold": 0},
            {"id": "spacing", "enabled": False, "threshold": 12},
        ])}
        resolved = {rule["id"]: rule for rule in rules.resolve_soft_rules(config)}
        self.assertEqual(resolved["fairness"]["threshold"], 0)
        self.assertEqual(resolved["fairness"]["weight"], 80)
        self.assertTrue(resolved["fairness"]["weight_effective"])
        self.assertFalse(resolved["spacing"]["enabled"])
        self.assertEqual(resolved["spacing"]["threshold"], 12)

    def test_legacy_hard_flags_cannot_disable_mandatory_rules(self):
        config = rules.get_effective_config({"enable_nlth_rules": "0", "fairness_cap_uses_credit": "0",
                                             "enable_l2g1_primary_calls": "0"})
        self.assertEqual(config["enable_nlth_rules"], "1")
        self.assertEqual(config["fairness_cap_uses_credit"], "1")
        self.assertEqual(config["enable_l2g1_primary_calls"], "1")

    def test_approved_defaults_ignore_retired_soft_toggles_and_zero_weights(self):
        resolved = {rule["id"]: rule for rule in rules.resolve_soft_rules({
            "enable_spacing_penalty": "0", "gamma_spacing": "0",
        })}
        self.assertTrue(resolved["spacing"]["enabled"])
        self.assertEqual(resolved["spacing"]["weight"], 10)

    def test_invalid_credit_window_uses_seven_day_default(self):
        self.assertEqual(rules.get_effective_config({"unavail_credit_days": "0"})["unavail_credit_days"], "7")

    def test_malformed_rule_json_uses_approved_defaults(self):
        for value in ("not json", "42", "null", "true"):
            self.assertEqual(len(rules.resolve_soft_rules({"scheduling_soft_rules": value})), 11)


class ValidationTests(unittest.TestCase):
    def codes(self, result, severity=None):
        return {issue["code"] for issue in result["issues"] if severity is None or issue["severity"] == severity}

    def test_complete_weekday_has_no_hard_violations(self):
        result = report()
        self.assertEqual(result["summary"]["hard_violations"], 0)
        self.assertEqual(result["coverage"]["required"], 5)
        self.assertEqual(result["coverage"]["filled"], 5)

    def test_split_groups_do_not_compare_call_totals_or_weekends_between_them(self):
        people = [person(4, "2A"), person(14, "2A"), person(5, "2A,2B"), person(6, "2B")]
        schedule = {"2026-06-06": {"2A": 4}, "2026-06-07": {"2A": 14},
                    "2026-06-13": {"2A": 4}, "2026-06-14": {"2A": 14}}
        result = report(schedule, people=people)
        cohorts = {group["id"]: group for group in result["cohorts"]}
        self.assertEqual(cohorts["G2A"]["name"], "2A surgeons")
        self.assertEqual(cohorts["G2B"]["name"], "2B surgeons")
        self.assertEqual([member["raw"] for member in cohorts["G2A"]["members"]], [2, 2])
        self.assertEqual([member["raw"] for member in cohorts["G2B"]["members"]], [0, 0])
        self.assertEqual((cohorts["G2A"]["range"], cohorts["G2B"]["range"]), (0, 0))
        self.assertEqual((cohorts["G2A"]["weekend_range"], cohorts["G2B"]["weekend_range"]), (0, 0))
        self.assertNotIn("fairness", self.codes(result, "soft"))
        self.assertNotIn("weekend_balance", self.codes(result, "soft"))
        breaches = {item["id"]: item["count"] for item in result["soft_breaches"]}
        self.assertEqual(breaches["fairness"], 0)
        self.assertEqual(breaches["weekend_balance"], 0)

    def test_group2_hard_cap_still_applies_to_both_new_fairness_pools(self):
        people = [person(4, "2A"), person(5, "2A,2B"), person(6, "2B")]
        schedule = {"2026-06-01": {"2A": 4, "2B": 6}, "2026-06-04": {"2A": 5}}
        result = report(schedule, people=people, max_calls_config={"2": 0})
        cap_issues = [issue for issue in result["issues"] if issue["code"] == "monthly_cap"]
        self.assertEqual({issue["surgeon_id"] for issue in cap_issues}, {4, 5, 6})
        self.assertTrue(all("G2 monthly limit" in issue["message"] for issue in cap_issues))
        self.assertTrue(all(issue["severity"] == "hard" and not issue["override"] for issue in cap_issues))

    def test_uro_only_combined_primary_is_covered_without_double_call(self):
        row = {**BASE_ROW, "1B": None, "Urology": 3}
        result = report({"2026-06-01": row})
        self.assertEqual(result["coverage"]["filled"], 4)
        self.assertFalse(result["coverage"]["daily"][0]["mirrored_1b"])
        row["1B"] = 1
        result = report({"2026-06-01": row})
        self.assertEqual(result["coverage"]["filled"], 5)
        self.assertTrue(result["coverage"]["daily"][0]["mirrored_1b"])
        self.assertNotIn("same_day_duties", self.codes(result))
        self.assertEqual(result["cohorts"][0]["members"][0]["raw"], 1)

    def test_explicit_1b_not_overwritten_with_uro_only(self):
        schedule = {"2026-06-01": {**BASE_ROW, "Urology": 3}}
        before = deepcopy(schedule)
        result = report(schedule)
        self.assertEqual(schedule, before)
        self.assertFalse(result["coverage"]["daily"][0]["mirrored_1b"])

    def test_fixed_empty_1b_is_not_silently_mirrored(self):
        schedule = {"2026-06-01": {**BASE_ROW, "1B": None, "Urology": 3}}
        result = report(schedule, preassignments={"2026-06-01": {"1B": -1}})
        self.assertFalse(result["coverage"]["daily"][0]["mirrored_1b"])
        self.assertIn({"day": "2026-06-01", "level": "1B"}, result["coverage"]["vacancies"])

    def test_holiday_requires_urology_and_counts_toward_weekend_cap(self):
        result = report({"2026-10-01": dict(BASE_ROW)}, config={"max_weekend_calls": "0"})
        self.assertEqual(result["coverage"]["required"], 6)
        self.assertIn({"day": "2026-10-01", "level": "Urology"}, result["coverage"]["vacancies"])
        self.assertIn("weekend_cap", self.codes(result, "hard"))

    def test_leave_is_hard_when_no_call_is_soft(self):
        result = report(availability={1: [{"date": "2026-06-01", "request_type": "study_leave"}]},
                        config={"no_call_hard": "0"})
        self.assertIn("study_leave", self.codes(result, "hard"))

    def test_derived_no_call_follows_shared_hard_soft_switch(self):
        availability = {1: [{"date": "2026-06-02", "request_type": "study_leave"}]}
        hard = report(availability=availability, config={"no_call_hard": "1"})
        soft = report(availability=availability, config={"no_call_hard": "0"})
        self.assertIn("no_call", self.codes(hard, "hard"))
        self.assertIn("no_call", self.codes(soft, "soft"))

    def test_preassigned_leave_and_eligibility_breaches_are_reported_as_overrides(self):
        schedule = {"2026-06-01": {**BASE_ROW, "1A": 6}}
        result = report(schedule, preassignments={"2026-06-01": {"1A": 6}},
                        availability={6: [{"date": "2026-06-01", "request_type": "unavailable"}]})
        issues = [item for item in result["issues"] if item["code"] in ("eligibility", "unavailable")]
        self.assertEqual(len(issues), 2)
        self.assertTrue(all(item["override"] for item in issues))

    def test_exceptional_primary_requires_distinct_qualified_1b(self):
        result = report({"2026-06-01": {**BASE_ROW, "1A": 4, "1B": 4, "Urology": 3}})
        self.assertIn("exceptional_primary_support", self.codes(result, "hard"))
        self.assertIn("same_day_duties", self.codes(result, "hard"))

    def test_supervised_2a_requires_qualified_supervisor(self):
        result = report({"2026-06-01": {**BASE_ROW, "2A": 4, "2B": 1, "1A": None}})
        self.assertIn("supervision_required", self.codes(result, "hard"))
        result = report({"2026-06-01": {**BASE_ROW, "2A": 4, "2B": 6}})
        self.assertNotIn("supervision_required", self.codes(result))

    def test_both_subgroup_pair_restrictions(self):
        first = report({"2026-06-01": {**BASE_ROW, "2A": 4, "2B": 9, "3": 10}})
        second = report({"2026-06-01": {**BASE_ROW, "3": 11, "4": 12}})
        self.assertIn("subgroup_2b_3", self.codes(first, "hard"))
        self.assertIn("subgroup_3_4", self.codes(second, "hard"))

    def test_rest_uses_calendar_dates_and_previous_month(self):
        schedule = {"2026-06-01": dict(BASE_ROW), "2026-06-04": dict(BASE_ROW)}
        result = report(schedule)
        self.assertNotIn("minimum_rest", self.codes(result))
        result = report({"2026-06-01": dict(BASE_ROW)}, prev_schedule={"2026-05-31": {"1A": 1}})
        self.assertIn("minimum_rest", self.codes(result, "hard"))

    def test_nlth_can_work_last_day_before_next_month_weekend(self):
        people = deepcopy(PEOPLE)
        next(item for item in people if item["id"] == 8)["nlth"] = True
        result = report({"2026-01-31": dict(BASE_ROW)}, people=people)
        self.assertNotIn("nlth_date", self.codes(result, "hard"))
        result = report({"2028-12-31": dict(BASE_ROW)}, people=people)
        self.assertNotIn("nlth_date", self.codes(result, "hard"))

    def test_group_cap_and_fixed_override_count_call_days(self):
        people = [person(1, "1B,Urology")]
        schedule = {"2026-06-01": {"1B": 1, "Urology": 1}}
        result = report(schedule, people=people, max_calls_config={"1": 1})
        self.assertNotIn("monthly_cap", self.codes(result))
        result = report(schedule, people=people, max_calls_config={"1": 0}, preassignments=schedule)
        cap = next(issue for issue in result["issues"] if issue["code"] == "monthly_cap")
        self.assertTrue(cap["override"])

    def test_minimum_shortfall_does_not_become_hard_violation(self):
        result = report(max_calls_config={"1": 10, "2": 10, "3": 10, "4": 10, "urology_min": 2})
        self.assertIn("minimum_urology", self.codes(result, "soft"))
        self.assertEqual(result["shortfalls"][0]["shortfall"], 2)

    def test_successive_weekends_including_previous_month(self):
        result = report({"2026-06-06": dict(BASE_ROW)}, prev_schedule={"2026-05-30": {"1A": 1}})
        self.assertIn("successive_weekends", self.codes(result, "soft"))

    def test_decrease_team_day_is_avoid_increase_is_prefer(self):
        avoided = report(team_day_prefs={"Team 1": {0: -1}})
        preferred = report(team_day_prefs={"Team 1": {0: 1}})
        self.assertIn("team_day_preference", self.codes(avoided, "soft"))
        self.assertNotIn("team_day_preference", self.codes(preferred))

    def test_soft_no_call_is_counted_once_with_individual_and_team_request(self):
        result = report(availability={1: [{"date": "2026-06-01", "request_type": "no_call"}]},
                        team_day_prefs={"Team 1": {0: 2}}, config={"no_call_hard": "0"})
        no_call = next(item for item in result["soft_breaches"] if item["id"] == "no_call")
        self.assertEqual(no_call["count"], 5)

    def test_unknown_assignee_remains_an_integrity_issue(self):
        result = report({"2026-06-01": {**BASE_ROW, "1A": "Missing person"}})
        self.assertIn("unknown_surgeon", self.codes(result, "hard"))


class IssueIdentityTests(unittest.TestCase):
    @staticmethod
    def issue(result, code, sid=None):
        return next(item for item in result["issues"]
                    if item["code"] == code and (sid is None or item["surgeon_id"] == sid))

    def cells(self, issue):
        return {(item["day"], item["level"]) for item in issue["affected_cells"]}

    def test_every_issue_has_json_safe_sha256_identity_and_cell_locations(self):
        result = report({"2026-06-01": {"1A": 4, "1B": 4, "2B": 9, "3": 10, "4": "Unknown"},
                         "2026-06-02": {"1A": 4}},
                        availability={4: [{"date": "2026-06-01", "request_type": "unavailable"}]},
                        max_calls_config={"2": 0, "urology_min": 2, "l2g1_1a_total": 0})
        self.assertTrue(result["issues"])
        for issue in result["issues"]:
            self.assertRegex(issue["id"], r"^[0-9a-f]{64}$")
            self.assertIsInstance(issue["affected_cells"], list)
            self.assertFalse(any(key.startswith("_") for key in issue))
        self.assertEqual(len({issue["id"] for issue in result["issues"]}), len(result["issues"]))
        json.dumps(result)

    def test_cell_identity_ignores_unrelated_edit_names_order_locks_and_acceptance_storage(self):
        schedule = {"2026-06-01": dict(BASE_ROW), "2026-06-04": dict(BASE_ROW)}
        availability = {1: [{"date": "2026-06-01", "request_type": "unavailable", "id": 4}]}
        before = self.issue(report(schedule, availability=availability), "unavailable", 1)
        changed = deepcopy(schedule)
        changed["2026-06-04"]["3"] = 11
        people = [{**surgeon, "name": f"Renamed {surgeon['id']}"} for surgeon in reversed(PEOPLE)]
        after = self.issue(report(changed, people=people, availability=availability,
                                  preassignments={"2026-06-01": {"1A": 1}},
                                  config={"schedule_exceptions_v1_2026_6_1": json.dumps([before["id"]]),
                                          "unrelated_setting": "changed"}), "unavailable", 1)
        self.assertFalse(before["override"])
        self.assertTrue(after["override"])
        self.assertNotEqual(before["name"], after["name"])
        self.assertEqual(before["id"], after["id"])

    def test_names_and_ids_identify_the_same_underlying_assignment(self):
        availability = {1: [{"date": "2026-06-01", "request_type": "no_call"}]}
        ids = report(availability=availability)
        names = {surgeon["id"]: surgeon["name"] for surgeon in PEOPLE}
        named = report({"2026-06-01": {level: names.get(sid) for level, sid in BASE_ROW.items()}},
                       availability=availability)
        self.assertEqual(self.issue(ids, "no_call")["id"], self.issue(named, "no_call")["id"])

    def test_eligibility_id_excludes_message_names_but_tracks_qualifications(self):
        schedule = {"2026-06-01": {"2B": 8}}
        before = self.issue(report(schedule), "eligibility")
        renamed = [{**surgeon, "name": "Different name"} if surgeon["id"] == 8 else surgeon for surgeon in PEOPLE]
        after = self.issue(report(schedule, people=renamed), "eligibility")
        self.assertNotEqual(before["message"], after["message"])
        self.assertEqual(before["id"], after["id"])
        changed = [{**surgeon, "call_levels": "3,4"} if surgeon["id"] == 8 else surgeon for surgeon in PEOPLE]
        self.assertNotEqual(before["id"], self.issue(report(schedule, people=changed), "eligibility")["id"])

    def test_request_and_team_no_call_highlight_all_permitted_duties(self):
        people = [person(1, "1B,Urology")]
        schedule = {"2026-06-01": {"1B": 1, "Urology": 1}}
        available = {1: [{"date": "2026-06-01", "request_type": "no_call"}]}
        result = report(schedule, people=people, availability=available, team_day_prefs={"Team 1": {0: 2}})
        expected = {("2026-06-01", "1B"), ("2026-06-01", "Urology")}
        for code in ("no_call", "team_no_call"):
            hard = self.issue(result, code)
            soft = self.issue(report(schedule, people=people, availability=available,
                                     team_day_prefs={"Team 1": {0: 2}}, config={"no_call_hard": 0}), code)
            self.assertEqual(self.cells(hard), expected)
            self.assertEqual(self.cells(soft), expected)
            self.assertEqual((hard["severity"], soft["severity"]), ("hard", "soft"))
            self.assertNotEqual(hard["id"], soft["id"])
        for kind in ("unavailable", "study_leave"):
            issue = self.issue(report(schedule, people=people,
                                      availability={1: [{"date": "2026-06-01", "request_type": kind}]}), kind)
            self.assertEqual(self.cells(issue), expected)

    def test_mirrored_primary_unavailable_highlights_both_primary_cells(self):
        schedule = {"2026-06-01": {"1A": 1, "1B": 1, "Urology": 3}}
        issue = self.issue(report(schedule, availability={1: [{"date": "2026-06-01", "request_type": "unavailable"}]}), "unavailable")
        self.assertEqual(self.cells(issue), {("2026-06-01", "1A"), ("2026-06-01", "1B")})

    def test_no_call_identity_tracks_source_and_assignee_but_not_request_record_id(self):
        def request(kind, record_id=1):
            return {1: [{"date": "2026-06-02", "request_type": kind, "id": record_id}]}
        before = self.issue(report(availability=request("study_leave")), "no_call")
        same = self.issue(report(availability=request("study_leave", 99)), "no_call")
        other_source = self.issue(report(availability=request("unavailable")), "no_call")
        self.assertEqual(before["id"], same["id"])
        self.assertNotEqual(before["id"], other_source["id"])
        schedule = {"2026-06-01": {**BASE_ROW, "1A": 4}}
        changed = self.issue(report(schedule, availability={4: request("study_leave")[1]}), "no_call")
        self.assertNotEqual(before["id"], changed["id"])

    def test_missing_partners_highlight_empty_cells_without_changing_override_scope(self):
        cases = [("supervision_required", {"2A": 4}, {"2A", "2B"}, PEOPLE),
                 ("supervisor_without_2a", {"2B": 6}, {"2A", "2B"}, PEOPLE),
                 ("exceptional_primary_support", {"1A": 4}, {"1A", "1B"}, PEOPLE),
                 ("urology_mirror", {"1B": 20}, {"1B", "Urology"}, PEOPLE + [person(20, "1B,Urology")])]
        for code, row, levels, people in cases:
            with self.subTest(code=code):
                schedule = {"2026-06-01": row}
                issue = self.issue(report(schedule, people=people, preassignments=schedule), code)
                self.assertEqual(self.cells(issue), {("2026-06-01", level) for level in levels})
                self.assertTrue(issue["override"])

    def test_partner_replacement_changes_same_violation_identity(self):
        first = self.issue(report({"2026-06-01": {"2A": 4, "2B": 1}}), "supervision_required")
        second = self.issue(report({"2026-06-01": {"2A": 4, "2B": 2}}), "supervision_required")
        self.assertNotEqual(first["id"], second["id"])

    def test_composite_subgroup_issues_locate_both_surgeons(self):
        for code, row, levels in (("subgroup_2b_3", {"2B": 9, "3": 10}, {"2B", "3"}),
                                 ("subgroup_3_4", {"3": 11, "4": 12}, {"3", "4"})):
            with self.subTest(code=code):
                issue = self.issue(report({"2026-06-01": row}), code)
                self.assertEqual(self.cells(issue), {("2026-06-01", level) for level in levels})
                swapped = dict(zip(row, reversed(list(row.values()))))
                self.assertNotEqual(issue["id"], self.issue(report({"2026-06-01": swapped}), code)["id"])

    def test_rest_highlights_both_dates_and_all_roles(self):
        people = [person(1, "1B,Urology")]
        schedule = {day: {"1B": 1, "Urology": 1} for day in ("2026-06-01", "2026-06-03")}
        issue = self.issue(report(schedule, people=people), "minimum_rest")
        expected = {(day, role) for day in schedule for role in ("1B", "Urology")}
        self.assertEqual(self.cells(issue), expected)
        changed = {"2026-06-01": schedule["2026-06-01"], "2026-06-02": schedule["2026-06-03"]}
        self.assertNotEqual(issue["id"], self.issue(report(changed, people=people), "minimum_rest")["id"])

    def test_boundary_rest_only_highlights_current_month_but_hashes_prior_roles(self):
        people = [person(1, "1B,Urology")]
        schedule = {"2026-06-01": {"1B": 1, "Urology": 1}}
        def prior(row):
            return self.issue(report(schedule, people=people, prev_schedule={"2026-05-30": row}), "minimum_rest")
        issue = prior({"1B": 1, "Urology": 1})
        self.assertEqual(self.cells(issue), {("2026-06-01", role) for role in ("1B", "Urology")})
        self.assertNotEqual(issue["id"], prior({"1B": 1})["id"])
        self.assertEqual(issue["previous_day"], "2026-05-30")

    def test_monthly_cap_highlights_actual_days_all_roles_and_tracks_limit_and_dates(self):
        people = [person(1, "1B,Urology")]
        schedule = {day: {"1B": 1, "Urology": 1} for day in ("2026-06-01", "2026-06-04")}
        issue = self.issue(report(schedule, people=people, max_calls_config={"1": 1}), "monthly_cap")
        self.assertEqual(self.cells(issue), {(day, level) for day in schedule for level in ("1B", "Urology")})
        lower = self.issue(report(schedule, people=people, max_calls_config={"1": 0}), "monthly_cap")
        self.assertNotEqual(issue["id"], lower["id"])
        moved = {"2026-06-01": schedule["2026-06-01"], "2026-06-05": schedule["2026-06-04"]}
        self.assertNotEqual(issue["id"], self.issue(report(moved, people=people, max_calls_config={"1": 1}), "monthly_cap")["id"])

    def test_role_and_weekend_caps_only_mark_relevant_assignments(self):
        schedule = {"2026-06-01": {"2B": 9}, "2026-06-04": {"3": 9}, "2026-06-06": {"2B": 9},
                    "2026-06-19": {"3": 9}}  # June 19 is a Hong Kong public holiday.
        result = report(schedule, max_calls_config={"l2g4_max_2b": 1, "3": 10}, config={"max_weekend_calls": 1})
        self.assertEqual(self.cells(self.issue(result, "subgroup_role_cap")),
                         {("2026-06-01", "2B"), ("2026-06-06", "2B")})
        self.assertEqual(self.cells(self.issue(result, "weekend_cap")),
                         {("2026-06-06", "2B"), ("2026-06-19", "3")})

    def test_combined_primary_cap_tracks_all_contributing_surgeons(self):
        people = PEOPLE + [person(14, "2A")]
        schedule = {"2026-06-01": {"1A": 4}, "2026-06-04": {"1A": 14}}
        issue = self.issue(report(schedule, people=people, max_calls_config={"l2g1_1a_total": 1}), "primary_total_cap")
        self.assertEqual(self.cells(issue), {(day, "1A") for day in schedule})
        schedule["2026-06-04"]["1A"] = 4
        self.assertNotEqual(issue["id"], self.issue(report(schedule, people=people,
                                                         max_calls_config={"l2g1_1a_total": 1}), "primary_total_cap")["id"])

    def test_fairness_identity_tracks_members_credits_and_assignments_not_other_cohorts(self):
        people = [person(4, "2A"), person(14, "2A"), person(5, "2A,2B"), person(6, "2B")]
        schedule = {"2026-06-01": {"1A": 4}, "2026-06-04": {"2A": 4}, "2026-06-07": {}}
        before = self.issue(report(schedule, people=people), "fairness")
        self.assertEqual(before["cohort"], "G2A")
        self.assertEqual(before["affected_cells"], [])
        other_cohort = deepcopy(schedule)
        other_cohort["2026-06-07"] = {"2A": 5}
        self.assertEqual(before["id"], self.issue(report(other_cohort, people=people), "fairness")["id"])
        moved = deepcopy(schedule)
        moved["2026-06-07"] = moved.pop("2026-06-04")
        moved["2026-06-04"] = {}
        self.assertNotEqual(before["id"], self.issue(report(moved, people=people), "fairness")["id"])
        credits = [{**surgeon, "manual_call_credit": -1} if surgeon["id"] in (4, 14) else surgeon for surgeon in people]
        credit_issue = self.issue(report(schedule, people=credits), "fairness")
        self.assertEqual(before["actual"], credit_issue["actual"])
        self.assertNotEqual(before["id"], credit_issue["id"])
        renamed_member = [{**surgeon, "id": 24} if surgeon["id"] == 14 else surgeon for surgeon in people]
        self.assertNotEqual(before["id"], self.issue(report(schedule, people=renamed_member), "fairness")["id"])

    def test_weekend_balance_same_extent_different_dates_gets_new_identity(self):
        people = [person(4, "2A"), person(14, "2A")]
        first = {"2026-06-06": {"2A": 4}, "2026-06-13": {}}
        second = {"2026-06-06": {}, "2026-06-13": {"2A": 4}}
        a = self.issue(report(first, people=people), "weekend_balance")
        b = self.issue(report(second, people=people), "weekend_balance")
        self.assertEqual(a["actual"], b["actual"])
        self.assertEqual(a["affected_cells"], [])
        self.assertNotEqual(a["id"], b["id"])


if __name__ == "__main__":
    unittest.main()
