import datetime
from ortools.sat.python import cp_model
import itertools

def _credit_calls_from_unavailability(unavailable_days: int, credit_window_days: int) -> int:
    """Return call-credit units: every `credit_window_days` unavailable days yields 1 credit."""
    if credit_window_days is None or credit_window_days < 1:
        credit_window_days = 7
    if unavailable_days <= 0:
        return 0
    return unavailable_days // credit_window_days

def _effective_fairness_cap(configured_cap: int) -> int:
    """Enforce cohort policy cap of <=1 while preserving stricter values (e.g., 0)."""
    return min(max(0, int(configured_cap)), 1)


def _manual_credit_calls_from_surgeon(surgeon: dict) -> int:
    """
    Manual call-credit bias:
    - UI signed credit: negative=fewer calls, positive=more calls
    - Solver credit semantics are inverse sign:
      positive solver credit => fewer expected calls.
    """
    # Preferred signed UI value, if available.
    if "manual_call_credit" in surgeon:
        try:
            signed_ui_credit = int(surgeon.get("manual_call_credit", 0) or 0)
        except Exception:
            signed_ui_credit = 0
        return -signed_ui_credit

    # Backward-compat fallback for split columns.
    try:
        less_credit = int(surgeon.get("manual_less_calls_credit", 0) or 0)
    except Exception:
        less_credit = 0
    try:
        more_credit = int(surgeon.get("manual_more_calls_credit", 0) or 0)
    except Exception:
        more_credit = 0
    less_credit = max(0, less_credit)
    more_credit = max(0, more_credit)
    return less_credit - more_credit


def _unified_fairness_credit_calls(unavailability_credit_calls: int, surgeon: dict) -> int:
    """Unified fairness credit = unavailability credit + manual call credit."""
    try:
        base = int(unavailability_credit_calls or 0)
    except Exception:
        base = 0
    return base + _manual_credit_calls_from_surgeon(surgeon or {})


def _horizon_prior_overall_calls(sid: int, horizon_prior_counts: dict | None) -> int:
    """Half-year prior total calls (1A/1B deduped per day + all other levels)."""
    if not isinstance(horizon_prior_counts, dict):
        return 0
    try:
        prior_level1_days = horizon_prior_counts.get("prior_level1_days")
        if isinstance(prior_level1_days, dict):
            prior_lvl1 = int(prior_level1_days.get(sid, 0))
        else:
            prior_levels = horizon_prior_counts.get("prior_levels", {})
            prior_lvl1 = int(prior_levels.get("1A", {}).get(sid, 0)) + int(prior_levels.get("1B", {}).get(sid, 0))
        prior_levels = horizon_prior_counts.get("prior_levels", {})
        prior_other = sum(
            int(prior_levels.get(lev, {}).get(sid, 0))
            for lev in ("Urology", "2A", "2B", "3", "4")
        )
        return prior_lvl1 + prior_other
    except Exception:
        return 0

def solve_schedule_or_tools(
    days, surgeons, prev_schedule=None, public_holidays=None, preassignments=None,
    time_limit_seconds=30, allow_empty=False, _diagnostic_run=False,
    _relax_fairness_caps=False, horizon_prior_counts=None, **overrides,
):
    """Solve the approved monthly policy, preserving fixed administrative choices.

    ``allow_empty`` and historic fairness arguments remain accepted for callers;
    clinical gaps are always permitted and monthly fairness never imposes a hard
    cap. Overrides provide a pure, database-free entry point for tests and tools.
    """
    import time
    from collections import defaultdict
    from scheduling_rules import (
        LEVELS, parse_levels, level2_group, cohort_memberships, fairness_cohort_memberships,
        derive_no_call_requests, is_weekend_or_holiday, fairness_credit,
        resolve_soft_rules, validate_schedule, normalize_schedule,
    )

    def integer(value, default=0):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    # Fetch only missing inputs. Supplying these five overrides never opens a DB.
    supplied = {
        "config": "get_global_config", "max_calls_config": "get_max_calls_config",
        "availability": "get_availability_requests", "team_day_prefs": "get_team_day_prefs",
    }
    inputs = {}
    for key, getter in supplied.items():
        if key == "max_calls_config" and "max_calls_override" in overrides:
            inputs[key] = overrides["max_calls_override"] or {}
        elif key in overrides:
            inputs[key] = overrides[key] or {}
        elif key + "_override" in overrides:
            inputs[key] = overrides[key + "_override"] or {}
        else:
            import helper
            inputs[key] = getattr(helper, getter)()
    config, caps = inputs["config"], inputs["max_calls_config"]
    availability = derive_no_call_requests(inputs["availability"])
    team_prefs = inputs["team_day_prefs"]
    rules = {r["id"]: r for r in resolve_soft_rules(config)}
    levels = tuple(LEVELS)
    errors = []
    try:
        parsed_days = [datetime.date.fromisoformat(str(day)) for day in days]
        if len(set(parsed_days)) != len(parsed_days) or parsed_days != sorted(parsed_days):
            errors.append("Schedule dates must be unique and in calendar order.")
        if not parsed_days:
            errors.append("At least one schedule date is required.")
    except (TypeError, ValueError):
        return {"errors": ["Schedule dates must use YYYY-MM-DD."]}, None
    days = [d.isoformat() for d in parsed_days]
    if parsed_days and len({(d.year, d.month) for d in parsed_days}) > 1:
        errors.append("A schedule must cover dates within one calendar month.")
    by_id = {}
    for surgeon in surgeons:
        sid = integer(surgeon.get("id"), -1)
        if sid < 0 or sid in by_id or not surgeon.get("name"):
            errors.append("Surgeons require unique nonnegative IDs and nonempty names.")
        by_id[sid] = surgeon
    if len({s.get("name") for s in surgeons}) != len(surgeons):
        errors.append("Surgeon names must be unique for the name-based schedule interface.")
    fixed = {}
    for day, row in (preassignments or {}).items():
        if day not in days or not isinstance(row, dict):
            errors.append(f"Invalid preassignment date or row: {day}.")
            continue
        for level, raw_sid in row.items():
            if level not in levels:
                errors.append(f"Unknown preassignment duty: {level}.")
                continue
            if raw_sid is None or raw_sid == "":
                continue
            sid = integer(raw_sid, -2)
            if sid not in by_id and sid != -1:
                errors.append(f"Unknown surgeon ID for {day} {level}.")
                continue
            fixed[(day, level)] = sid
    if errors:
        return {"errors": errors, "__report__": {"integrity_errors": errors}}, None

    model = cp_model.CpModel()
    ids = list(by_id)
    eligibility = {sid: set(parse_levels(s.get("call_levels", ""))) for sid, s in by_id.items()}
    subgroup = {sid: level2_group(s) for sid, s in by_id.items()}
    nlth_ids = {sid for sid, s in by_id.items() if str(s.get("nlth", "0")).lower() in ("1", "true")}
    uro_only = {sid for sid in ids if eligibility[sid] == {"Urology"}}
    dual34 = {sid for sid in ids if {"3", "4"} <= eligibility[sid]}
    subgroup4 = {sid for sid in ids if subgroup[sid] == 4}
    exceptional = {sid for sid in ids if subgroup[sid] == 1 and "1A" not in eligibility[sid]}
    holidays = public_holidays or set()
    weekend = {day: is_weekend_or_holiday(day, holidays) for day in days}
    fixed_days = {sid: {day for (day, _), who in fixed.items() if who == sid} for sid in ids}
    fixed_roles = {(sid, lev): {day for (day, role), who in fixed.items() if who == sid and role == lev}
                   for sid in ids for lev in levels}

    unavailable, nocall = defaultdict(set), defaultdict(set)
    for sid_raw, requests in availability.items():
        sid = integer(sid_raw, -1)
        for request in requests:
            raw_date = request.get("date")
            date_str = raw_date.isoformat() if isinstance(raw_date, datetime.date) else str(raw_date)
            if request.get("request_type") in ("unavailable", "study_leave"):
                unavailable[sid].add(date_str)
            if request.get("request_type") == "no_call":
                nocall[sid].add(date_str)
    for day, date in zip(days, parsed_days):
        for sid, surgeon in by_id.items():
            team = team_prefs.get(surgeon.get("team"), {})
            pref = integer(team.get(date.weekday(), team.get(str(date.weekday()), 0)))
            if pref == 2:
                nocall[sid].add(day)
    hard_no_call = str(config.get("no_call_hard", "1")) == "1"

    prior = normalize_schedule(prev_schedule or {}, surgeons)
    prior_days = defaultdict(set)
    for day, row in prior.items():
        try:
            date = datetime.date.fromisoformat(day)
        except (TypeError, ValueError):
            continue
        for sid in set(row.values()) - {None, -1}:
            if sid in by_id:
                prior_days[sid].add(date)

    # Every duty has at most one selected surgeon; no selection means uncovered.
    # Ineligible fixed choices are admitted explicitly, without admitting further
    # ineligible automatic assignments.
    x = {}
    for day, date in zip(days, parsed_days):
        for level in levels:
            for sid, surgeon in by_id.items():
                key = (day, level, sid)
                is_fixed = fixed.get((day, level)) == sid
                if (day, level) in fixed and not is_fixed:
                    continue
                eligible = level in eligibility[sid]
                if level == "2A":
                    eligible = subgroup[sid] in (1, 2)
                elif level == "2B":
                    eligible = subgroup[sid] in (3, 4)
                elif level == "1A":
                    eligible = eligible or sid in exceptional
                elif level == "1B":
                    # Declared 1A surgeons may appear in the mirrored 1B role.
                    eligible = eligible or "1A" in eligibility[sid]
                if not is_fixed:
                    if not eligible or day in unavailable[sid] or (hard_no_call and day in nocall[sid]):
                        continue
                    if any(0 < (date - past).days < 3 for past in prior_days[sid]):
                        continue
                    if sid in nlth_ids and not (
                        weekend[day] and is_weekend_or_holiday((date + datetime.timedelta(days=1)).isoformat(), holidays)
                    ):
                        continue
                var = model.NewBoolVar(f"call_{day}_{level}_{sid}")
                x[key] = var
                if is_fixed:
                    model.Add(var == 1)
            model.Add(sum(x.get((day, level, sid), 0) for sid in ids) <= 1)

    def var(day, level, sid):
        return x.get((day, level, sid), 0)

    def filled(day, level):
        return sum(var(day, level, sid) for sid in ids)

    def both_fixed(day, level_a, sid_a, level_b, sid_b):
        return fixed.get((day, level_a)) == sid_a and fixed.get((day, level_b)) == sid_b

    def bool_or(name, values):
        values = list(values)
        result = model.NewBoolVar(name)
        model.AddMaxEquality(result, values or [0])
        return result

    def bool_and(name, first, second):
        result = model.NewBoolVar(name)
        model.Add(result <= first)
        model.Add(result <= second)
        model.Add(result >= first + second - 1)
        return result

    assigned = {(day, sid): bool_or(f"assigned_{day}_{sid}", (var(day, lev, sid) for lev in levels))
                for day in days for sid in ids}
    urology_only = {day: sum(var(day, "Urology", sid) for sid in uro_only) for day in days}

    # Every prohibited pair stays prohibited if either assignment is automatic.
    # A pair that the administrator explicitly fixed is preserved and reported.
    for day in days:
        for sid in ids:
            for lev_a, lev_b in itertools.combinations(levels, 2):
                if both_fixed(day, lev_a, sid, lev_b, sid):
                    continue
                pair = {lev_a, lev_b}
                if pair == {"1B", "Urology"} and {"1B", "Urology"} <= eligibility[sid]:
                    continue
                if pair == {"1A", "1B"} and "1A" in eligibility[sid]:
                    model.Add(var(day, lev_a, sid) + var(day, lev_b, sid) <= 1 + urology_only[day])
                else:
                    model.Add(var(day, lev_a, sid) + var(day, lev_b, sid) <= 1)
            if "1B" not in eligibility[sid] and fixed.get((day, "1B")) != sid:
                model.Add(var(day, "1B", sid) <= var(day, "1A", sid))
                model.Add(var(day, "1B", sid) <= urology_only[day])
            if sid in exceptional and fixed.get((day, "1A")) != sid:
                # Exceptional 1A needs a separate, declared-qualified 1B.
                model.Add(var(day, "1A", sid) <= sum(
                    var(day, "1B", other) for other in ids
                    if other != sid and "1B" in eligibility[other]
                ))
            if {"1B", "Urology"} <= eligibility[sid]:
                if fixed.get((day, "1B")) != sid:
                    mirror_primary = var(day, "1A", sid) if "1A" in eligibility[sid] else 0
                    model.Add(var(day, "1B", sid) <= var(day, "Urology", sid) + mirror_primary)
                else:
                    # The fixed 1B may override missing Urology, but an automatic
                    # different Urology assignment must not extend that conflict.
                    for other in ids:
                        if other != sid and fixed.get((day, "Urology")) != other:
                            mirror_primary = var(day, "1A", sid) if "1A" in eligibility[sid] and other in uro_only else 0
                            model.Add(var(day, "Urology", other) <= mirror_primary)

        for set_ids, lev_a, lev_b in ((subgroup4, "2B", "3"), (dual34, "3", "4")):
            for sid_a in set_ids:
                for sid_b in set_ids:
                    if not both_fixed(day, lev_a, sid_a, lev_b, sid_b):
                        model.Add(var(day, lev_a, sid_a) + var(day, lev_b, sid_b) <= 1)

        supervised = sum(var(day, "2A", sid) for sid in ids if subgroup[sid] == 1)
        for sid in ids:
            if subgroup[sid] == 1 and fixed.get((day, "2A")) != sid:
                model.Add(var(day, "2A", sid) <= sum(var(day, "2B", supervisor) for supervisor in ids if subgroup[supervisor] in (3, 4)))
            if subgroup[sid] == 2:
                for supervisor in ids:
                    if not both_fixed(day, "2A", sid, "2B", supervisor):
                        model.Add(var(day, "2A", sid) + var(day, "2B", supervisor) <= 1)
            if fixed.get((day, "2B")) != sid:
                model.Add(var(day, "2B", sid) <= supervised)

    for sid in ids:
        for index, day in enumerate(days):
            for other_index in range(index + 1, len(days)):
                other_day = days[other_index]
                distance = (parsed_days[other_index] - parsed_days[index]).days
                if distance >= 3:
                    break
                if day in fixed_days[sid] and other_day in fixed_days[sid]:
                    continue
                model.Add(assigned[(day, sid)] + assigned[(other_day, sid)] <= 1)

    counts = {sid: sum(assigned[(day, sid)] for day in days) for sid in ids}
    weekend_counts = {sid: sum(assigned[(day, sid)] for day in days if weekend[day]) for sid in ids}

    def cap_terms(terms, configured, fixed_count):
        limit = max(0, integer(configured, len(days)))
        model.Add(sum(terms) <= max(limit, fixed_count))

    # Maximum-call settings retain their existing broad G1-G4 membership.
    cap_cohorts = cohort_memberships(surgeons)
    for label, members in cap_cohorts.items():
        group_key = str(label).lower().removeprefix("g")
        limit = caps.get(group_key, config.get("max_calls_level1", 10) if group_key == "1" else len(days))
        for member in members:
            sid = member["id"] if isinstance(member, dict) else member
            cap_terms((assigned[(day, sid)] for day in days), limit, len(fixed_days[sid]))
    # NLTH is excluded from fairness, but retains the same eligibility-group cap.
    for sid, surgeon in by_id.items():
        if sid not in nlth_ids:
            continue
        group_keys = []
        if eligibility[sid] & {"1A", "1B"}:
            group_keys.append("1")
        if subgroup[sid] in (1, 2, 3):
            group_keys.append("2")
        if "3" in eligibility[sid] and sid not in dual34:
            group_keys.append("3")
        if "4" in eligibility[sid]:
            group_keys.append("4")
        for group in group_keys:
            cap_terms((assigned[(day, sid)] for day in days), caps.get(group, len(days)), len(fixed_days[sid]))
    for sid in ids:
        role_limits = {}
        if sid in subgroup4:
            role_limits.update({"2B": caps.get("l2g4_max_2b", 1), "3": caps.get("l2g4_max_3", caps.get("3", len(days)))})
        if sid in dual34:
            role_limits.update({"3": caps.get("level34_max_3", caps.get("3", len(days))), "4": caps.get("level34_max_4", caps.get("4", len(days)))})
        if sid in uro_only:
            role_limits["Urology"] = caps.get("urology_max", 6)
        if subgroup[sid] == 1:
            role_limits["1A"] = caps.get("l2g1_1a", caps.get("l2g1_1ab", 4))
        for role, limit in role_limits.items():
            cap_terms((var(day, role, sid) for day in days), limit, len(fixed_roles[(sid, role)]))
        if sid not in nlth_ids:
            cap_terms((assigned[(day, sid)] for day in days if weekend[day]),
                      config.get("max_weekend_calls", 3), len({day for day in fixed_days[sid] if weekend[day]}))
    cap_terms((var(day, "1A", sid) for day in days for sid in ids if subgroup[sid] == 1),
              caps.get("l2g1_1a_total", 8),
              sum(len(fixed_roles[(sid, "1A")]) for sid in ids if subgroup[sid] == 1))

    # Equal coverage reward for the five daily clinical duties plus Urology on
    # weekends/PH. The dependent supervisor is never an extra coverage reward.
    coverage_terms = [filled(day, level) for day in days for level in ("1A", "1B", "2A", "3", "4")]
    coverage_terms += [filled(day, "Urology") for day in days if weekend[day]]
    required_slots = len(coverage_terms)
    uncovered = required_slots - sum(coverage_terms)

    penalties = defaultdict(list)
    # Monthly and weekend balance use the same pools as the live report.
    fairness_cohorts = fairness_cohort_memberships(surgeons, config=config)
    fairness_ranges, fairness_overflows, fairness_dispersion = [], [], []
    dispersion_upper_sum = 0
    target = _effective_fairness_cap(integer(rules.get("fairness", {}).get("threshold", config.get("fairness_hard_cap_range", 1)), 1))
    credit = {sid: fairness_credit(by_id[sid], availability, days, config) for sid in ids}
    range_upper_sum = 0
    for group_name, members in fairness_cohorts.items():
        group_ids = [member["id"] if isinstance(member, dict) else member for member in members]
        if len(group_ids) < 2:
            continue
        lower = min(credit[sid] for sid in group_ids)
        upper = len(days) + max(credit[sid] for sid in group_ids)
        totals = []
        for sid in group_ids:
            total = model.NewIntVar(lower, upper, f"fair_total_{group_name}_{sid}")
            model.Add(total == counts[sid] + credit[sid])
            totals.append(total)
        highest = model.NewIntVar(lower, upper, f"fair_max_{group_name}")
        lowest = model.NewIntVar(lower, upper, f"fair_min_{group_name}")
        model.AddMaxEquality(highest, totals)
        model.AddMinEquality(lowest, totals)
        difference = model.NewIntVar(0, upper - lower, f"fair_range_{group_name}")
        model.Add(difference == highest - lowest)
        overflow = model.NewIntVar(0, max(0, upper - lower - target), f"fair_overflow_{group_name}")
        model.AddMaxEquality(overflow, [difference - target, 0])
        fairness_ranges.append(difference)
        fairness_overflows.append(overflow)
        range_upper_sum += upper - lower
        n = len(totals)
        deviation_bound = n * (upper - lower)
        for index, total in enumerate(totals):
            deviation = model.NewIntVar(0, deviation_bound, f"fair_dispersion_{group_name}_{index}")
            model.AddAbsEquality(deviation, n * total - sum(totals))
            fairness_dispersion.append(deviation)
            dispersion_upper_sum += deviation_bound
    # Preserve the target first, then ranges, then the interior distribution.
    # Proven bounds make these internal priorities exact, rather than relying on
    # arbitrary weights. Advanced weights compare this whole fairness rule with
    # other rules only when the administrator places them in the same tier.
    range_scale = dispersion_upper_sum + 1
    overflow_scale = range_upper_sum * range_scale + dispersion_upper_sum + 1
    fairness_expr = (sum(fairness_overflows) * overflow_scale
                     + sum(fairness_ranges) * range_scale + sum(fairness_dispersion))
    penalties["fairness"].append(fairness_expr)
    penalties["primary_avoidance"].extend(var(day, "1A", sid) for day in days for sid in exceptional)
    if not hard_no_call:
        penalties["no_call"].extend(assigned[(day, sid)] for day in days for sid in ids if day in nocall[sid])

    threshold = max(3, integer(rules.get("spacing", {}).get("threshold", config.get("spacing_threshold", 7)), 7))
    for sid in ids:
        for i, day in enumerate(days):
            for j in range(i + 1, len(days)):
                distance = (parsed_days[j] - parsed_days[i]).days
                if distance >= threshold:
                    break
                if distance >= 3:
                    penalties["spacing"].append(bool_and(f"close_{sid}_{day}_{days[j]}", assigned[(day, sid)], assigned[(days[j], sid)]))
            for past in prior_days[sid]:
                if 3 <= (parsed_days[i] - past).days < threshold:
                    penalties["spacing"].append(assigned[(day, sid)])
    for group_name, members in fairness_cohorts.items():
        group_ids = [member["id"] if isinstance(member, dict) else member for member in members]
        if len(group_ids) > 1:
            highest = model.NewIntVar(0, len(days), f"weekend_max_{group_name}")
            lowest = model.NewIntVar(0, len(days), f"weekend_min_{group_name}")
            model.AddMaxEquality(highest, [weekend_counts[sid] for sid in group_ids])
            model.AddMinEquality(lowest, [weekend_counts[sid] for sid in group_ids])
            penalties["weekend_balance"].append(highest - lowest)

    def saturday(date):
        return date - datetime.timedelta(days=(date.weekday() - 5) % 7)

    for sid in ids:
        buckets = defaultdict(list)
        for date, day in zip(parsed_days, days):
            if date.weekday() >= 5:
                buckets[saturday(date)].append(assigned[(day, sid)])
        previous_weekends = {saturday(date) for date in prior_days[sid] if date.weekday() >= 5}
        weekend_flags = {week: bool_or(f"weekend_{sid}_{week}", values) for week, values in buckets.items()}
        for week, flag in weekend_flags.items():
            prior_week = week - datetime.timedelta(days=7)
            if prior_week in previous_weekends:
                penalties["consecutive_weekends"].append(flag)
            elif prior_week in weekend_flags:
                penalties["consecutive_weekends"].append(bool_and(f"successive_{sid}_{week}", flag, weekend_flags[prior_week]))
    for date, day in zip(parsed_days, days):
        for sid, surgeon in by_id.items():
            team = team_prefs.get(surgeon.get("team"), {})
            preference = integer(team.get(date.weekday(), team.get(str(date.weekday()), 0)))
            if preference in (-1, 1):
                penalties["team_days"].append(-preference * assigned[(day, sid)])
        if weekend[day]:
            penalties["urology_weekends"].extend(var(day, "Urology", sid) for sid in uro_only)
    teams = sorted({s.get("team") for s in surgeons if s.get("team")})
    team_totals = []
    for team in teams:
        values = [bool_or(f"team_{team}_{day}", (assigned[(day, sid)] for sid, s in by_id.items() if s.get("team") == team))
                  for day in days if weekend[day]]
        team_totals.append(sum(values))
    if len(teams) > 1:
        for index, total in enumerate(team_totals):
            deviation = model.NewIntVar(0, len(days) * len(teams), f"team_deviation_{index}")
            model.AddAbsEquality(deviation, len(teams) * total - sum(team_totals))
            penalties["team_weekends"].append(deviation)
    for sid in ids:
        targets = []
        if sid in uro_only:
            targets.append(("minimum_urology", integer(caps.get("urology_min", 2), 2)))
        if sid in nlth_ids:
            targets.append(("minimum_nlth", integer(config.get("min_calls_nlth", 3), 3)))
        for rule, minimum in targets:
            minimum = max(0, minimum)
            shortfall = model.NewIntVar(0, minimum, f"{rule}_{sid}")
            model.AddMaxEquality(shortfall, [minimum - counts[sid], 0])
            penalties[rule].append(shortfall)

    # Soft controls may reorder/group soft stages, never coverage/hard rules.
    tiers = defaultdict(list)
    tier_rules = defaultdict(list)
    for rule_id, rule in rules.items():
        if rule.get("enabled", True) and penalties[rule_id]:
            weight = max(0, integer(rule.get("weight", 1), 1))
            if weight:
                priority = max(1, integer(rule.get("priority", 3), 3))
                tiers[priority].append(weight * sum(penalties[rule_id]))
                tier_rules[priority].append(rule_id)
    stages = [("clinical_coverage", uncovered, ["coverage"])] + [
        (f"soft_priority_{priority}", sum(tiers[priority]), tier_rules[priority]) for priority in sorted(tiers)
    ]
    # Last tie-break removes optional work that improves no prior objective.
    optional_work = sum(filled(day, "Urology") for day in days if not weekend[day]) + sum(filled(day, "2B") for day in days)
    stages.append(("optional_work_tiebreak", optional_work, []))
    for (day, role, sid), variable in x.items():
        model.AddHint(variable, int(fixed.get((day, role)) == sid))
    started = time.monotonic()
    if overrides.get("request_deadline") is not None:
        time_limit_seconds = max(0.05, min(float(time_limit_seconds), overrides["request_deadline"] - started))
    deadline = started + max(0.05, float(time_limit_seconds))
    stage_results = []
    best_solver, best_status = None, None
    cancel_event = overrides.get("cancel_event")
    cancelled = overrides.get("cancel_check")
    progress_callback = overrides.get("progress_callback")

    def is_cancelled():
        return bool((cancel_event is not None and cancel_event.is_set()) or
                    (callable(cancelled) and cancelled()))

    def progress(payload):
        if callable(progress_callback):
            try:
                progress_callback(payload)
            except Exception:
                pass

    def budget_weight(stage):
        name, _, rule_ids = stage
        if name == "clinical_coverage":
            return 6.0
        if "fairness" in rule_ids:
            return 8.0
        if name == "optional_work_tiebreak":
            return 0.25
        return 2.0 if rule_ids == ["primary_avoidance"] else 3.0

    for index, (stage_name, expression, ids_in_stage) in enumerate(stages):
        if is_cancelled():
            stage_results.append({"name": stage_name, "rules": ids_in_stage, "status": "CANCELLED", "proven_optimal": False})
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stage_results.append({"name": stage_name, "rules": ids_in_stage, "status": "NOT_RUN_TIME_LIMIT", "proven_optimal": False})
            continue
        solver = cp_model.CpSolver()
        # Share a single total budget; reserve time for lower priorities.
        reserved_weight = sum(budget_weight(stage) for stage in stages[index:])
        solver.parameters.max_time_in_seconds = max(0.01, remaining * budget_weight(stages[index]) / reserved_weight)
        solver.parameters.num_search_workers = max(1, integer(overrides.get("num_search_workers", 8), 8))
        solver.parameters.random_seed = 0
        model.Minimize(expression)
        progress({"stage": stage_name, "rules": ids_in_stage, "status": "RUNNING",
                  "completed_stages": list(stage_results)})
        stop_monitor = None
        if cancel_event is not None or callable(cancelled):
            import threading
            stop_monitor = threading.Event()
            def monitor_cancel(done=stop_monitor, current_solver=solver):
                while not done.wait(0.1):
                    if is_cancelled():
                        current_solver.StopSearch()
                        break
            threading.Thread(target=monitor_cancel, daemon=True).start()
        try:
            status = solver.Solve(model)
        finally:
            if stop_monitor is not None:
                stop_monitor.set()
        solved = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        item = {"name": stage_name, "rules": ids_in_stage, "status": solver.StatusName(status),
                "proven_optimal": status == cp_model.OPTIMAL, "wall_time_seconds": solver.WallTime()}
        if solved:
            value = int(round(solver.ObjectiveValue()))
            item.update({"value": value, "best_bound": solver.BestObjectiveBound()})
            if "fairness" in ids_in_stage:
                item["fairness_overflow"] = sum(solver.Value(v) for v in fairness_overflows)
                item["fairness_target_status"] = (
                    "met" if item["fairness_overflow"] == 0 else
                    "proven_impossible_at_this_priority" if status == cp_model.OPTIMAL and ids_in_stage == ["fairness"] else
                    "not_proven"
                )
            model.Add(expression <= value)
            # Hints speed up later stages; they are never hard assignments.
            model.ClearHints()
            for variable in x.values():
                model.AddHint(variable, solver.Value(variable))
            best_solver, best_status = solver, status
        if not solved and best_solver is not None and status != cp_model.MODEL_INVALID:
            # An earlier stage already supplied a valid incumbent for this
            # expression. Preserve its achieved quality even when this stage
            # could not finish a fresh search within its time allocation.
            incumbent = int(best_solver.Value(expression))
            model.Add(expression <= incumbent)
            item.update({"value": incumbent, "incumbent_from_earlier_stage": True})
            if "fairness" in ids_in_stage:
                item["fairness_overflow"] = sum(best_solver.Value(v) for v in fairness_overflows)
                item["fairness_target_status"] = "met" if item["fairness_overflow"] == 0 else "not_proven"
        stage_results.append(item)
        progress({"stage": stage_name, **item, "completed_stages": list(stage_results)})
        if not solved:
            # Preserve the last valid schedule rather than discarding it because
            # a lower-priority optimization exhausted its allotted time.
            if best_solver is None or status == cp_model.MODEL_INVALID:
                break
    if best_solver is None:
        return {"errors": ["No schedule was found within the solve budget."],
                "__report__": {"stages": stage_results, "solver_status": "no_solution"}}, None

    schedule_ids = {day: {lev: next((sid for sid in ids if best_solver.Value(var(day, lev, sid))), None)
                         for lev in levels} for day in days}
    solution = {day: {lev: by_id[sid]["name"] if sid is not None else None for lev, sid in row.items()}
                for day, row in schedule_ids.items()}
    report = validate_schedule(
        schedule_ids, surgeons, days=days, availability=inputs["availability"],
        config=config, max_calls_config=caps, public_holidays=holidays,
        prev_schedule=prev_schedule or {}, preassignments=preassignments or {},
        team_day_prefs=team_prefs,
    )
    all_stages_proven = all(item.get("proven_optimal", False) for item in stage_results) and len(stage_results) == len(stages)
    report.update({"stages": stage_results, "solver_status": "OPTIMAL" if all_stages_proven else "FEASIBLE",
                   "last_stage_solver_status": best_solver.StatusName(best_status),
                   "optimization_proven_optimal": all_stages_proven,
                   "required_slots": required_slots, "uncovered_required_slots": best_solver.Value(uncovered),
                   "monthly_fairness_only": True, "fixed_overrides_preserved": True,
                   "time_limit_seconds": float(time_limit_seconds)})
    report["coverage_proven_optimal"] = bool(stage_results and stage_results[0].get("proven_optimal"))
    report["fairness_target_status"] = next((s.get("fairness_target_status", "not_proven") for s in stage_results if "fairness" in s.get("rules", [])), "disabled_or_not_run")
    if fairness_overflows and sum(best_solver.Value(v) for v in fairness_overflows) == 0:
        report["fairness_target_status"] = "met"
    report["cancelled"] = is_cancelled()
    solution["__solver_mode__"] = "monthly_priority_policy"
    solution["__report__"] = report
    return solution, best_solver.ObjectiveValue()
