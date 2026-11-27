"""Independent behavioral checks against the solver's shared policy validator."""
import datetime
import os
import random
import unittest

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import scheduler
import scheduling_rules as rules


def person(sid, levels, *, team=None, nlth=False, credit=0):
    return {"id": sid, "name": f"Surgeon {sid}", "call_levels": levels,
            "team": team or f"Team {sid % 4}", "nlth": nlth, "manual_call_credit": credit}


def controls(*enabled, **changes):
    values = [{"id": r["id"], "enabled": r["id"] in enabled,
               "priority": index + 1, "weight": 1}
              for index, r in enumerate(rules.SOFT_RULES)]
    for item in values:
        item.update(changes.get(item["id"], {}))
    return {"scheduling_soft_rules": values, "max_weekend_calls": "10", "min_calls_nlth": "0"}


class SolverValidatorParityTests(unittest.TestCase):
    def run_case(self, days, surgeons, *, availability=None, config=None, caps=None,
                 fixed=None, previous=None, holidays=None, teams=None, time_limit=4):
        config = config if config is not None else controls("fairness", "primary_avoidance", "spacing")
        caps = caps if caps is not None else {"1": 10, "2": 10, "3": 10, "4": 10,
                                              "urology_min": 0, "urology_max": 6}
        inputs = {"days": days, "surgeons": surgeons, "availability": availability or {},
                  "config": config, "max_calls_config": caps, "preassignments": fixed or {},
                  "prev_schedule": previous or {}, "public_holidays": holidays or set(),
                  "team_day_prefs": teams or {}}
        schedule, _ = scheduler.solve_schedule_or_tools(**inputs, time_limit_seconds=time_limit,
                                                        num_search_workers=1)
        self.assertNotIn("errors", schedule, schedule)
        report = rules.validate_schedule(schedule, surgeons, **{k: v for k, v in inputs.items() if k != "surgeons"})
        unapproved = [issue for issue in report["issues"] if issue["severity"] == "hard" and not issue["override"]]
        self.assertEqual(unapproved, [], unapproved)
        internal = schedule["__report__"]
        self.assertEqual(internal["coverage"]["empty"], internal["uncovered_required_slots"])
        self.assertEqual(report["coverage"]["empty"], internal["uncovered_required_slots"])
        self.assertEqual(report["cohorts"], internal["cohorts"])
        counts = rules.call_days_by_surgeon(schedule, surgeons)
        for cohort in report["cohorts"]:
            for member in cohort["members"]:
                self.assertEqual(member["raw"], len(counts[member["id"]]))
                self.assertEqual(member["adjusted"], member["raw"] + member["credit"])
        return schedule, report

    def test_diverse_seven_day_roster_has_no_automatic_hard_breaches(self):
        days = [(datetime.date(2026, 11, 23) + datetime.timedelta(days=i)).isoformat() for i in range(7)]
        surgeons = [
            person(1, "1A,1B", credit=-20), person(2, "1A,1B", credit=20),
            person(3, "1A,1B"), person(4, "1B,Urology"), person(5, "1A,1B"),
            person(6, "Urology"), person(7, "2A"), person(8, "2A,2B"),
            person(9, "2B"), person(10, "2B,3"), person(11, "2B,3"),
            person(12, "3"), person(13, "3,4"), person(14, "3,4"),
            person(15, "4"), person(16, "4", nlth=True), person(17, "2A,2B"),
        ]
        availability = {1: [{"date": "2026-11-26", "request_type": "study_leave"}],
                        7: [{"date": "2026-11-28", "request_type": "no_call"}]}
        self.run_case(days, surgeons, availability=availability, holidays={"2026-11-25"},
                      previous={"2026-11-21": {"1A": "Surgeon 3", "4": "Surgeon 15"}},
                      teams={"Team 2": {4: 2}}, time_limit=5)

    def test_noncontiguous_dates_use_calendar_rest_not_list_position(self):
        days = ["2027-01-01", "2027-01-04", "2027-01-07"]
        schedule, _ = self.run_case(days, [person(1, "3")], config=controls())
        self.assertTrue(all(schedule[day]["3"] == "Surgeon 1" for day in days))

    def test_previous_month_rest_blocks_only_dates_less_than_three_days_apart(self):
        days = ["2027-01-01", "2027-01-02", "2027-01-03"]
        schedule, _ = self.run_case(days, [person(1, "3")], config=controls(),
                                    previous={"2026-12-31": {"3": "Surgeon 1"}})
        self.assertIsNone(schedule[days[0]]["3"])
        self.assertIsNone(schedule[days[1]]["3"])
        self.assertEqual(schedule[days[2]]["3"], "Surgeon 1")

    def test_nlth_checks_following_actual_day_across_year_end(self):
        schedule, _ = self.run_case(["2026-12-31"], [person(1, "3", nlth=True)],
                                    config=controls(), holidays={"2026-12-31", "2027-01-01"})
        self.assertEqual(schedule["2026-12-31"]["3"], "Surgeon 1")

    def test_explicit_overrides_do_not_allow_further_automatic_breaches(self):
        surgeons = [person(1, "1A,1B"), person(2, "2A"), person(3, "2A,2B"),
                    person(4, "2B"), person(5, "3,4"), person(6, "3,4")]
        days = ["2027-02-01", "2027-02-02", "2027-02-03", "2027-02-04"]
        fixed = {days[0]: {"1A": 2, "1B": 2, "Urology": 1, "2A": 3, "2B": 4, "3": 5, "4": 6},
                 days[1]: {"1A": 2}}
        schedule, report = self.run_case(days, surgeons, fixed=fixed,
                                        caps={"1": 0, "2": 0, "3": 0, "4": 0, "l2g1_1a": 0},
                                        availability={2: [{"date": days[0], "request_type": "unavailable"}]})
        self.assertTrue(any(i["severity"] == "hard" for i in report["issues"]))
        for day, assignments in fixed.items():
            for level, sid in assignments.items():
                self.assertEqual(schedule[day][level], f"Surgeon {sid}")

    def test_mirrored_primary_and_dual_urology_count_once_per_day(self):
        surgeons = [person(1, "1A,1B,Urology"), person(2, "Urology"), person(3, "1B,Urology")]
        days = ["2027-03-01", "2027-03-04"]
        schedule, report = self.run_case(days, surgeons, config=controls(), fixed={
            days[0]: {"1A": 1, "Urology": 2}, days[1]: {"1B": 3, "Urology": 3}})
        counts = rules.call_days_by_surgeon(schedule, surgeons)
        self.assertEqual(schedule[days[0]]["1B"], "Surgeon 1")
        self.assertEqual(len(counts[3]), 1)
        member = next(m for c in report["cohorts"] for m in c["members"] if m["id"] == 3)
        self.assertEqual(member["raw"], 1)

    def test_fixed_empty_1b_and_urology_only_coverage_agree(self):
        self.run_case(["2027-03-01"], [person(1, "1A"), person(2, "Urology")],
                      config=controls(), fixed={"2027-03-01": {"1A": 1, "1B": -1, "Urology": 2}})

    def test_extreme_signed_credit_does_not_make_monthly_model_infeasible(self):
        surgeons = [person(1, "3", credit=-10000), person(2, "3", credit=10000)]
        schedule, report = self.run_case(["2027-03-01", "2027-03-04", "2027-03-07"], surgeons,
                                        config=controls("fairness"))
        g3 = next(c for c in report["cohorts"] if c["id"] == "G3")
        self.assertGreater(g3["range"], 10000)
        self.assertEqual(sum(schedule[d]["3"] is not None for d in ("2027-03-01", "2027-03-04", "2027-03-07")), 3)
        self.assertTrue(all(schedule[d]["3"] == "Surgeon 2" for d in ("2027-03-01", "2027-03-04", "2027-03-07")))
        self.assertEqual(schedule["__report__"]["fairness_target_status"], "proven_impossible_at_this_priority")

    def test_solo_fairness_weight_does_not_change_achieved_range_or_coverage(self):
        people = [person(1, "3"), person(2, "3"), person(3, "3")]
        days = ["2027-03-01", "2027-03-04", "2027-03-07", "2027-03-10"]
        reports = []
        for weight in (1, 9999):
            config = controls("fairness", fairness={"weight": weight})
            setting = next(r for r in rules.resolve_soft_rules(config) if r["id"] == "fairness")
            self.assertFalse(setting["weight_effective"])
            _, report = self.run_case(days, people, config=config)
            reports.append(report)
        self.assertEqual(reports[0]["coverage"], reports[1]["coverage"])
        self.assertEqual([c["range"] for c in reports[0]["cohorts"]], [c["range"] for c in reports[1]["cohorts"]])

    def test_successive_weekend_history_is_reported_and_optimized(self):
        people = [person(1, "3"), person(2, "3")]
        schedule, report = self.run_case(["2027-05-01"], people, config=controls("consecutive_weekends"),
                                        previous={"2027-04-24": {"3": "Surgeon 1"}})
        self.assertEqual(schedule["2027-05-01"]["3"], "Surgeon 2")
        self.assertFalse(any(i["code"] == "successive_weekends" for i in report["issues"]))

    def test_seeded_fixed_conflicts_never_extend_to_automatic_assignments(self):
        days = ["2027-06-01", "2027-06-02", "2027-06-04", "2027-06-07"]
        people = [person(1, "1A,1B,Urology"), person(2, "1A,1B"), person(3, "Urology"),
                  person(4, "2A"), person(5, "2A,2B"), person(6, "2B,3"),
                  person(7, "3,4"), person(8, "4", nlth=True)]
        for seed in range(8):
            randomizer = random.Random(seed)
            fixed = {day: {level: randomizer.choice([-1, *range(1, 9)])
                           for level in rules.LEVELS if randomizer.random() < 0.22}
                     for day in days}
            with self.subTest(seed=seed):
                self.run_case(days, people, fixed=fixed, config=controls("fairness"),
                              caps={"1": 1, "2": 1, "3": 1, "4": 1, "urology_min": 0,
                                    "l2g1_1a": 1, "l2g1_1a_total": 1}, time_limit=2)

    def test_individual_and_team_soft_no_call_have_one_assignment_penalty(self):
        day = "2027-06-01"
        config = controls("no_call")
        config["no_call_hard"] = "0"
        schedule, report = self.run_case([day], [person(1, "3", team="A")], config=config,
                                        availability={1: [{"date": day, "request_type": "no_call"}]},
                                        teams={"A": {1: 2}})
        stage = next(s for s in schedule["__report__"]["stages"] if s["rules"] == ["no_call"])
        breach = next(b for b in report["soft_breaches"] if b["id"] == "no_call")
        self.assertEqual(stage["value"], breach["count"])


if __name__ == "__main__":
    unittest.main()
