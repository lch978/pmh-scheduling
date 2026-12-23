"""Shared, database-free scheduling policy, counters and validation.

The solver, manual editor and publication preview consume the same definitions.
Validation describes breaches; it does not reject administrator overrides.
"""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
import hashlib
import json


LEVELS = ("1A", "1B", "Urology", "2A", "2B", "3", "4")
DAILY_REQUIRED_LEVELS = ("1A", "1B", "2A", "3", "4")
LEAVE_TYPES = frozenset(("unavailable", "study_leave"))
COHORT_LABELS = {
    "G1": "Primary calls",
    "G2": "Level 2",
    "G3": "Level 3",
    "G4": "Level 4",
}
FAIRNESS_COHORT_LABELS = {
    "G1": COHORT_LABELS["G1"],
    "G2A": "2A surgeons",
    "G2B": "2B surgeons",
    "G3": COHORT_LABELS["G3"],
    "G4": COHORT_LABELS["G4"],
}


def _integer(value, default=0, minimum=None, maximum=None):
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _flag(value, default=True):
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def parse_levels(value):
    if isinstance(value, dict):
        value = value.get("call_levels", "")
    if isinstance(value, (list, tuple, set)):
        parts = value
    else:
        parts = str(value or "").split(",")
    found = {str(part).strip().strip("\"'") for part in parts}
    return [level for level in LEVELS if level in found]


def level2_group(surgeon):
    levels = set(parse_levels(surgeon))
    if "2A" in levels:
        return 2 if "2B" in levels else 1
    if "2B" in levels:
        return 4 if "3" in levels else 3
    return None


@lru_cache(maxsize=16)
def _holidays_for_year(year):
    import holidays
    return frozenset(day.isoformat() for day in holidays.HK(years=[year]))


def holiday_dates(years):
    """Hong Kong public holidays, including any explicitly requested next year."""
    if isinstance(years, int):
        years = [years]
    result = set()
    for year in years or []:
        result.update(_holidays_for_year(int(year)))
    return result


def is_weekend_or_holiday(day, public_holidays=None):
    current = as_date(day)
    if current is None:
        return False
    supplied = {as_date(value) for value in public_holidays or []}
    return (
        current.weekday() >= 5
        or current in supplied
        or current.isoformat() in _holidays_for_year(current.year)
    )


def weekend_key(day):
    """The Saturday identifying a calendar weekend; weekdays have no weekend."""
    current = as_date(day)
    if current is None or current.weekday() < 5:
        return None
    return (current - timedelta(days=current.weekday() - 5)).isoformat()


def derive_no_call_requests(availability):
    """Return original requests plus idempotently derived pre-leave no-call days.

    Explicit no-call entries keep their identity. When they coincide with a
    derived day, ``derived_sources`` records the additional reason. Removing
    the explicit entry later exposes the derived request without losing it.
    """
    output = {}
    for raw_sid, requests in (availability or {}).items():
        try:
            sid = int(raw_sid)
        except (TypeError, ValueError):
            continue
        originals = []
        seen = set()
        for request in requests or []:
            if not isinstance(request, dict) or request.get("automatic"):
                continue
            current = as_date(request.get("date"))
            if current is None:
                continue
            item = dict(request)
            item["date"] = current.isoformat()
            item.pop("derived_sources", None)
            key = (item["date"], item.get("request_type"))
            if key not in seen:
                originals.append(item)
                seen.add(key)
        by_day = defaultdict(list)
        for item in originals:
            if item.get("request_type") in LEAVE_TYPES and not item.get("skip_pre_leave_no_call"):
                source_date = as_date(item["date"])
                if source_date == date.min:
                    continue
                preceding = (source_date - timedelta(days=1)).isoformat()
                by_day[preceding].append({
                    "date": item["date"],
                    "request_type": item["request_type"],
                })
        for preceding, sources in sorted(by_day.items()):
            explicit = next((item for item in originals if item["date"] == preceding
                             and item.get("request_type") == "no_call"), None)
            if explicit is not None:
                explicit["derived_sources"] = sources
            else:
                originals.append({
                    "date": preceding,
                    "request_type": "no_call",
                    "automatic": True,
                    "source_date": sources[0]["date"],
                    "source_type": sources[0]["request_type"],
                    "sources": sources,
                })
        output[sid] = sorted(originals, key=lambda item: (
            item["date"], str(item.get("request_type", "")), bool(item.get("automatic"))))
    return output


SOFT_RULES = [
    {"id": "fairness", "label": "Monthly call fairness",
     "description": "Keep each cohort's credit-adjusted call range within its target, then improve its distribution.",
     "priority": 1, "weight": 100, "threshold": 1},
    {"id": "primary_avoidance", "label": "Avoid exceptional 1A assignments",
     "description": "Avoid using 2A-only surgeons on 1A when higher-priority goals can still be met.",
     "priority": 2, "weight": 50},
    {"id": "no_call", "label": "Respect soft no-call requests",
     "description": "Avoid individual, automatic pre-leave and team no-call requests when no-call mode is soft.",
     "priority": 3, "weight": 10, "legacy_weight": "gamma_no_call",
     "legacy_toggle": "enable_availability_nocall_penalty"},
    {"id": "spacing", "label": "Prefer longer rest between calls",
     "description": "Prefer the configured spacing beyond the mandatory three-calendar-day minimum.",
     "priority": 3, "weight": 10, "threshold": 7,
     "legacy_weight": "gamma_spacing", "legacy_toggle": "enable_spacing_penalty"},
    {"id": "weekend_balance", "label": "Weekend and holiday balance",
     "description": "Balance weekend and public-holiday call days within cohorts.",
     "priority": 3, "weight": 50, "legacy_weight": "gamma_weekend_balance",
     "legacy_toggle": "enable_weekend_balance"},
    {"id": "consecutive_weekends", "label": "Avoid successive weekends",
     "description": "Avoid a call on both of two successive calendar weekends, including known previous-month history.",
     "priority": 3, "weight": 20, "legacy_weight": "gamma_consec_weekend",
     "legacy_toggle": "enable_weekend_consecutive_penalty"},
    {"id": "team_days", "label": "Team weekday preferences",
     "description": "Prefer or avoid each team's configured weekdays; team no-call uses the separate no-call policy.",
     "priority": 3, "weight": 10, "legacy_weight": "gamma_team_pref",
     "legacy_toggle": "enable_team_day_prefs"},
    {"id": "team_weekends", "label": "Weekend team distribution",
     "description": "Balance how many weekend and holiday dates each team covers, counting a team once per date.",
     "priority": 3, "weight": 50, "legacy_weight": "gamma_weekend_team_diversity",
     "legacy_toggle": "enable_weekend_team_diversity_enable"},
    {"id": "urology_weekends", "label": "Prefer weekday Urology-only calls",
     "description": "Prefer weekday duties for Urology-only surgeons when higher-priority goals permit.",
     "priority": 3, "weight": 50, "legacy_weight": "gamma_urology_weekend",
     "legacy_toggle": "enable_urology_weekend_penalty"},
    {"id": "minimum_urology", "label": "Urology-only minimum targets",
     "description": "Meet configured Urology-only call targets where possible and report shortfalls.",
     "priority": 3, "weight": 50},
    {"id": "minimum_nlth", "label": "NLTH minimum targets",
     "description": "Meet configured NLTH call targets where possible and report shortfalls.",
     "priority": 3, "weight": 50},
]


def get_effective_config(config=None):
    """Apply the approved policy without changing stored configuration rows."""
    result = dict(config or {})
    defaults = {
        "no_call_hard": "1", "spacing_threshold": "7", "unavail_credit_days": "7",
        "max_weekend_calls": "3", "min_calls_nlth": "3", "fairness_hard_cap_range": "1",
    }
    for key, value in defaults.items():
        result.setdefault(key, value)
    result["fairness_hard_cap_range"] = str(_integer(result["fairness_hard_cap_range"], 1, 0, 1))
    credit_window = _integer(result["unavail_credit_days"], 7)
    result["unavail_credit_days"] = str(min(366, credit_window if credit_window > 0 else 7))
    result["spacing_threshold"] = str(_integer(result["spacing_threshold"], 7, 3, 31))
    result["no_call_hard"] = "1" if _flag(result["no_call_hard"], True) else "0"
    if result.get("l2g4_balance_group") != "G2B":
        result["l2g4_balance_group"] = "G3"
    result.update({
        "fairness_cap_uses_credit": "1", "enable_unavail_credit": "1",
        "enable_l2g1_primary_calls": "1", "fairness_horizon": "monthly",
        "fairness_fallback_policy": "auto_relax", "enable_level2_supervision": "1",
        "enable_group4_2B3_ban": "1", "enable_nlth_rules": "1",
        "enable_max_calls_level1": "1", "enable_force_1B_weekend": "1",
    })
    return result


def resolve_soft_rules(config=None):
    config = get_effective_config(config)
    stored = config.get("scheduling_soft_rules", [])
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except (TypeError, ValueError):
            stored = []
    if isinstance(stored, dict):
        stored = [dict(value, id=key) for key, value in stored.items() if isinstance(value, dict)]
    if not isinstance(stored, (list, tuple)):
        stored = []
    overrides = {item.get("id"): item for item in stored or [] if isinstance(item, dict)}
    result = []
    for definition in SOFT_RULES:
        item = {key: value for key, value in definition.items() if not key.startswith("legacy_")}
        # The agreed baseline enables all preferences. Old toggles and zero
        # weights belonged to a different model; only an explicit new-policy
        # override disables a rule in this local version.
        item["enabled"] = True
        old_weight = _integer(config.get(definition.get("legacy_weight")), definition["weight"])
        item["weight"] = min(10000, old_weight if old_weight > 0 else definition["weight"])
        if item["id"] == "fairness":
            item["threshold"] = _integer(config.get("fairness_hard_cap_range"), 1, 0, 1)
        elif item["id"] == "spacing":
            item["threshold"] = _integer(config.get("spacing_threshold"), 7, 3, 31)
        override = overrides.get(item["id"], {})
        item["enabled"] = _flag(override.get("enabled"), item["enabled"])
        item["priority"] = _integer(override.get("priority"), item["priority"], 1, 20)
        item["weight"] = _integer(override.get("weight"), item["weight"], 1, 10000)
        if item["id"] in ("fairness", "spacing") and "threshold" in override:
            bounds = (0, 1) if item["id"] == "fairness" else (3, 31)
            item["threshold"] = _integer(override["threshold"], item["threshold"], *bounds)
        result.append(item)
    priority_counts = Counter(item["priority"] for item in result if item["enabled"])
    for item in result:
        item["weight_effective"] = priority_counts[item["priority"]] > 1
    return sorted(result, key=lambda item: (item["priority"], next(
        index for index, definition in enumerate(SOFT_RULES) if definition["id"] == item["id"])))


def cohort_memberships(surgeons, include_nlth=False):
    groups = {key: [] for key in COHORT_LABELS}
    for surgeon in surgeons or []:
        if surgeon.get("id") is None or (_flag(surgeon.get("nlth"), False) and not include_nlth):
            continue
        levels = set(parse_levels(surgeon))
        l2group = level2_group(surgeon)
        if levels & {"1A", "1B"}:
            groups["G1"].append(surgeon)
        if l2group in (1, 2, 3):
            groups["G2"].append(surgeon)
        if ("3" in levels or l2group == 4) and not {"3", "4"}.issubset(levels):
            groups["G3"].append(surgeon)
        if "4" in levels:
            groups["G4"].append(surgeon)
    for members in groups.values():
        members.sort(key=lambda surgeon: (str(surgeon.get("name", "")).casefold(), int(surgeon["id"])))
    return groups


def fairness_cohort_memberships(surgeons, include_nlth=False, *, config=None):
    """Separate supervised 2A fairness from dual-qualified/2B-only fairness.

    These are comparison pools, not assignment eligibility or monthly-cap
    groups. A dual 2A+2B surgeon stays in G2B even when assigned to 2A; every
    actual call day still contributes to that surgeon's workload. Broad G2
    membership remains available to enforce the existing Group 2 maximum.
    Only 2B+3 surgeons normally balanced in G3 can move to G2B. Surgeons
    with both 3 and 4 keep their G4 assignment.
    """
    groups = cohort_memberships(surgeons, include_nlth=include_nlth)
    supervisors = [s for s in groups["G2"] if level2_group(s) in (2, 3)]
    if (config or {}).get("l2g4_balance_group") == "G2B":
        supervisors.extend(s for s in groups["G3"] if level2_group(s) == 4)
        supervisors.sort(key=lambda s: (str(s.get("name", "")).casefold(), int(s["id"])))
        groups["G3"] = [s for s in groups["G3"] if level2_group(s) != 4]
    return {
        "G1": groups["G1"],
        "G2A": [surgeon for surgeon in groups["G2"] if level2_group(surgeon) == 1],
        "G2B": supervisors,
        "G3": groups["G3"],
        "G4": groups["G4"],
    }


def normalize_schedule(schedule, surgeons):
    by_name = {str(surgeon.get("name", "")): int(surgeon["id"])
               for surgeon in surgeons or [] if surgeon.get("id") is not None}
    result = {}
    for raw_day, row in (schedule if isinstance(schedule, dict) else {}).items():
        current = as_date(raw_day)
        if current is None or not isinstance(row, dict):
            continue
        result[current.isoformat()] = {}
        for level in LEVELS:
            value = row.get(level)
            if value in (None, "", -1, "-1"):
                sid = None
            elif isinstance(value, str) and value in by_name:
                sid = by_name[value]
            else:
                try:
                    sid = int(value)
                except (TypeError, ValueError):
                    sid = None
            result[current.isoformat()][level] = sid
    return result


def call_days_by_surgeon(schedule, surgeons):
    result = {int(surgeon["id"]): set() for surgeon in surgeons or [] if surgeon.get("id") is not None}
    for day, row in normalize_schedule(schedule, surgeons).items():
        for sid in set(row.values()) - {None}:
            if sid in result:
                result[sid].add(day)
    return result


def leave_credit(surgeon, availability, days, config=None):
    config = get_effective_config(config)
    window = _integer(config.get("unavail_credit_days"), 7, 1, 366)
    allowed_days = {as_date(day) for day in days or []}
    sid = int(surgeon["id"])
    requests = (availability or {}).get(sid, (availability or {}).get(str(sid), []))
    unavailable = {as_date(item.get("date")) for item in requests or []
                   if isinstance(item, dict) and item.get("request_type") in LEAVE_TYPES}
    return len((unavailable - {None}) & allowed_days) // window


def manual_credit(surgeon):
    """Positive solver credit means fewer expected calls, inverse to UI sign."""
    if "manual_call_credit" in surgeon:
        return -_integer(surgeon.get("manual_call_credit"), 0)
    return max(0, _integer(surgeon.get("manual_less_calls_credit"), 0)) - max(
        0, _integer(surgeon.get("manual_more_calls_credit"), 0))


def fairness_credit(surgeon, availability, days, config=None):
    return leave_credit(surgeon, availability, days, config) + manual_credit(surgeon)


def fairness_summary(schedule, surgeons, days, availability=None, config=None):
    config = get_effective_config(config)
    allowed_days = {as_date(day).isoformat() for day in days or [] if as_date(day) is not None}
    counts = call_days_by_surgeon(schedule, surgeons)
    fairness_rule = next(item for item in resolve_soft_rules(config) if item["id"] == "fairness")
    target = fairness_rule["threshold"]
    result = []
    for key, members in fairness_cohort_memberships(surgeons, config=config).items():
        rows = []
        for surgeon in members:
            sid = int(surgeon["id"])
            raw = len(counts.get(sid, set()) & allowed_days)
            leave = leave_credit(surgeon, availability, days, config)
            manual = manual_credit(surgeon)
            rows.append({
                "id": sid, "surgeon_id": sid, "name": surgeon.get("name", str(sid)),
                "raw": raw, "calls": raw, "leave_credit": leave, "manual_credit": manual,
                "credit": leave + manual, "adjusted": raw + leave + manual,
            })
        values = [row["adjusted"] for row in rows]
        spread = max(values) - min(values) if values else 0
        result.append({
            "id": key, "key": key.lower(), "name": FAIRNESS_COHORT_LABELS[key], "label": FAIRNESS_COHORT_LABELS[key],
            "members": rows, "range": spread, "target": target,
            "overflow": max(0, spread - target), "within_target": spread <= target,
            "enabled": fairness_rule["enabled"],
        })
    return result


def validate_schedule(schedule, surgeons, *, days=None, availability=None, config=None,
                      max_calls_config=None, public_holidays=None, prev_schedule=None,
                      preassignments=None, team_day_prefs=None):
    """Describe every applicable breach, including explicitly overridden ones.

    Unknown IDs/invalid dates remain integrity issues; callers may reject those
    before persistence. Scheduling issues are warnings and never veto a save.
    """
    config = get_effective_config(config)
    max_calls = dict(max_calls_config or {})
    rules = {item["id"]: item for item in resolve_soft_rules(config)}
    people = {int(surgeon["id"]): surgeon for surgeon in surgeons or [] if surgeon.get("id") is not None}
    roster = normalize_schedule(schedule, surgeons)
    target_days = sorted({as_date(day).isoformat() for day in (days if days is not None else roster)
                          if as_date(day) is not None})
    target_set = set(target_days)
    roster = {day: roster.get(day, {level: None for level in LEVELS}) for day in target_days}
    previous = normalize_schedule(prev_schedule, surgeons)
    requests = derive_no_call_requests(availability or {})
    fixed = normalize_schedule(preassignments, surgeons)
    fixed_positions = set()
    for raw_day, row in (preassignments or {}).items():
        current = as_date(raw_day)
        if current is None or not isinstance(row, dict):
            continue
        day = current.isoformat()
        for level, value in row.items():
            if level in LEVELS and value not in (None, "") and roster.get(day, {}).get(level) == fixed.get(day, {}).get(level):
                fixed_positions.add((day, level))

    issues = []
    seen_issues = set()

    def active(rule):
        return rules[rule]["enabled"] and rules[rule]["weight"] > 0

    def ordered_positions(positions):
        return sorted(set(positions), key=lambda item: (item[0], LEVELS.index(item[1])))

    def assignments(positions):
        return [{"day": day, "level": level,
                 "surgeon_id": (roster if day in target_set else previous).get(day, {}).get(level)}
                for day, level in ordered_positions(positions)]

    def person_positions(sid, selected_days=None, role=None, include_prior=False):
        rows = {**previous, **roster} if include_prior else roster
        return [(day, level) for day, row in rows.items()
                if selected_days is None or day in selected_days
                for level, assigned in row.items()
                if assigned == sid and (role is None or role == level)]

    def qualifications(sids):
        return [{"surgeon_id": sid, "levels": parse_levels(people.get(sid, {}))}
                for sid in sorted(set(sids) - {None})]

    def add(code, severity, message, day=None, level=None, sid=None, positions=(), override=None,
            affected_positions=None, related_positions=(), identity=None, **details):
        if override is None:
            override = bool(positions) and all(position in fixed_positions for position in positions)
        key = (code, day, level, sid, message)
        if key in seen_issues:
            return
        seen_issues.add(key)
        # Highlight scope and override scope are deliberately separate: a fixed
        # source may override a missing partner, which must still be highlighted.
        affected = list(positions if affected_positions is None else affected_positions)
        if not affected and day in target_set and level in LEVELS:
            affected = [(day, level)]
        affected = ordered_positions((day, level) for day, level in affected
                                     if day in target_set and level in LEVELS)
        fingerprint = {
            "version": 1, "code": code, "severity": severity, "day": day,
            "level": level, "surgeon_id": sid, "details": details,
            "assignments": assignments([*affected, *related_positions]),
            "context": identity or {},
        }
        issue_id = hashlib.sha256(json.dumps(fingerprint, sort_keys=True, separators=(",", ":"),
                                             ensure_ascii=True, default=str).encode("utf-8")).hexdigest()
        issues.append({
            "id": issue_id,
            "affected_cells": [{"day": day, "level": level} for day, level in affected],
            "code": code, "severity": severity, "day": day, "level": level,
            "surgeon_id": sid, "name": people.get(sid, {}).get("name") if sid is not None else None,
            "message": message, "override": bool(override), **details,
        })

    for raw_day, raw_row in (schedule or {}).items():
        if str(raw_day).startswith("__"):
            continue
        current = as_date(raw_day)
        if current is None or not isinstance(raw_row, dict):
            add("invalid_schedule_row", "hard", "A schedule row has an invalid date or shape.", str(raw_day),
                identity={"row": raw_row})
            continue
        for level, value in raw_row.items():
            if level not in LEVELS:
                add("unknown_level", "hard", f"Unknown call level {level}.", current.isoformat(), str(level),
                    identity={"value": value})
            elif value not in (None, "", -1, "-1") and normalize_schedule({raw_day: raw_row}, surgeons)[current.isoformat()][level] not in people:
                add("unknown_surgeon", "hard", "The assignment does not identify a current surgeon.", current.isoformat(), level,
                    identity={"value": value})

    required_total = 0
    covered_total = 0
    vacancies = []
    daily_coverage = []
    all_calls = call_days_by_surgeon(roster, surgeons)
    prior_calls = call_days_by_surgeon(previous, surgeons)
    fixed_call_days = defaultdict(set)
    role_days = defaultdict(lambda: defaultdict(set))
    for day, row in roster.items():
        for level, sid in row.items():
            if sid in people:
                role_days[sid][level].add(day)
                if (day, level) in fixed_positions:
                    fixed_call_days[sid].add(day)

    no_call_hard = _flag(config.get("no_call_hard"), True)
    soft_metrics = Counter()
    soft_no_call_days = set()
    for day, row in roster.items():
        current = as_date(day)
        a, b, uro, second, supervisor = (row[level] for level in ("1A", "1B", "Urology", "2A", "2B"))
        uro_only = uro in people and set(parse_levels(people[uro])) == {"Urology"}
        primary_can_share = a in people and "1A" in parse_levels(people[a])
        # The generated and saved schedule explicitly names the shared 1A/1B
        # surgeon. An empty editor cell remains a vacancy; never hide a clear
        # operation or inflate coverage by inferring an unrecorded assignment.
        mirrored = uro_only and primary_can_share and b == a
        required = list(DAILY_REQUIRED_LEVELS)
        if is_weekend_or_holiday(day, public_holidays):
            required.append("Urology")
        covered = []
        for level in required:
            filled = row[level] in people or (level == "1B" and mirrored)
            if filled:
                covered.append(level)
            else:
                vacancies.append({"day": day, "level": level})
        required_total += len(required)
        covered_total += len(covered)
        daily_coverage.append({"day": day, "required": required, "covered": covered,
                               "mirrored_1b": mirrored})

        by_person = defaultdict(list)
        for level, sid in row.items():
            if sid not in people:
                continue
            by_person[sid].append(level)
            levels = parse_levels(people[sid])
            l2group = level2_group(people[sid])
            eligible = level in levels
            if level == "2A":
                eligible = l2group in (1, 2)
            elif level == "2B":
                eligible = l2group in (3, 4)
            elif level == "1A" and l2group == 1:
                eligible = True
            elif level == "1B" and mirrored and sid == a:
                eligible = True
            if not eligible:
                add("eligibility", "hard", f"{people[sid].get('name', sid)} is not eligible for {level}.",
                    day, level, sid, [(day, level)], identity={"qualifications": qualifications([sid])})
        for sid, levels in by_person.items():
            allowed_pair = set(levels) == {"1B", "Urology"} and {"1B", "Urology"}.issubset(parse_levels(people[sid]))
            allowed_mirror = set(levels) == {"1A", "1B"} and mirrored
            if len(levels) > 1 and not (allowed_pair or allowed_mirror):
                add("same_day_duties", "hard", f"The surgeon covers incompatible duties: {', '.join(levels)}.",
                    day, "/".join(levels), sid, [(day, level) for level in levels],
                    identity={"qualifications": qualifications([sid, uro]) if set(levels) == {"1A", "1B"}
                              else qualifications([sid])},
                    related_positions=[(day, "Urology")] if set(levels) == {"1A", "1B"} else [])
            matching = [item for item in requests.get(sid, []) if item["date"] == day]
            for request in matching:
                kind = request.get("request_type")
                if kind in LEAVE_TYPES:
                    add(kind, "hard", f"Assigned during {kind.replace('_', ' ')}.", day, levels[0], sid,
                        [(day, level) for level in levels])
                elif kind == "no_call" and (no_call_hard or active("no_call")):
                    sources = request.get("sources", request.get("derived_sources", []))
                    add("no_call", "hard" if no_call_hard else "soft",
                        "Assigned on an automatic pre-leave no-call day." if request.get("automatic") else "Assigned on a no-call request day.",
                        day, levels[0], sid, [(day, level) for level in levels], automatic=bool(request.get("automatic")),
                        identity={"sources": sorted(({"date": source["date"], "request_type": source["request_type"]}
                                                     for source in sources),
                                                    key=lambda source: (source["date"], source["request_type"]))})
                    if not no_call_hard:
                        soft_no_call_days.add((day, sid))
            team = people[sid].get("team")
            prefs = (team_day_prefs or {}).get(team, {}) or {}
            preference = _integer(prefs.get(current.weekday(), prefs.get(str(current.weekday()), 0)), 0)
            if preference == 2 and (no_call_hard or active("no_call")):
                add("team_no_call", "hard" if no_call_hard else "soft", "Assigned on the team's no-call weekday.",
                    day, levels[0], sid, [(day, level) for level in levels],
                    identity={"team": team, "weekday": current.weekday(), "preference": preference})
                if not no_call_hard:
                    soft_no_call_days.add((day, sid))
            elif preference == -1 and active("team_days"):
                add("team_day_preference", "soft", "Assigned on a weekday the team prefers to avoid.",
                    day, levels[0], sid, affected_positions=[(day, level) for level in levels],
                    identity={"team": team, "weekday": current.weekday(), "preference": preference})
                soft_metrics["team_days"] += 1
            if _flag(people[sid].get("nlth"), False):
                if not (is_weekend_or_holiday(current, public_holidays)
                        and is_weekend_or_holiday(current + timedelta(days=1), public_holidays)):
                    add("nlth_date", "hard", "NLTH requires both the call date and following date to be a weekend or public holiday.",
                        day, levels[0], sid, [(day, level) for level in levels],
                        identity={"call_is_weekend_or_holiday": is_weekend_or_holiday(current, public_holidays),
                                  "next_is_weekend_or_holiday": is_weekend_or_holiday(current + timedelta(days=1), public_holidays)})

        if second in people:
            group = level2_group(people[second])
            if group == 1 and (supervisor not in people or level2_group(people[supervisor]) not in (3, 4)):
                positions = [(day, "2A")]
                if (day, "2B") in fixed_positions:
                    positions.append((day, "2B"))
                if supervisor in people and (day, "2B") not in positions:
                    positions.append((day, "2B"))
                add("supervision_required", "hard", "Supervised 2A requires a separate qualified 2B supervisor.",
                    day, "2B", second, positions, affected_positions=[(day, "2A"), (day, "2B")],
                    identity={"qualifications": qualifications([second, supervisor])})
            elif group == 2 and supervisor in people:
                add("unnecessary_supervisor", "hard", "Independent 2A requires 2B to be empty.",
                    day, "2B", supervisor, [(day, "2A"), (day, "2B")],
                    identity={"qualifications": qualifications([second])})
        elif supervisor in people:
            add("supervisor_without_2a", "hard", "2B has no 2A duty to supervise.", day, "2B", supervisor,
                [(day, "2B")], affected_positions=[(day, "2A"), (day, "2B")])
        if a in people and level2_group(people[a]) == 1 and "1A" not in parse_levels(people[a]):
            soft_metrics["primary_avoidance"] += 1
            if active("primary_avoidance"):
                add("exceptional_primary", "soft", "A 2A-only surgeon covers 1A.", day, "1A", a)
            if b not in people or b == a or "1B" not in parse_levels(people[b]):
                positions = [(day, "1A")]
                if b is not None or (day, "1B") in fixed_positions:
                    positions.append((day, "1B"))
                add("exceptional_primary_support", "hard", "A 2A-only surgeon on 1A requires a separate qualified 1B surgeon.",
                    day, "1B", a, positions, affected_positions=[(day, "1A"), (day, "1B")],
                    identity={"qualifications": qualifications([a, b])})
        if b in people and not mirrored and {"1B", "Urology"}.issubset(parse_levels(people[b])) and uro != b:
            positions = [(day, "1B")]
            if uro is not None or (day, "Urology") in fixed_positions:
                positions.append((day, "Urology"))
            add("urology_mirror", "hard", "A dual-qualified 1B surgeon must also cover Urology.", day, "Urology", b, positions,
                affected_positions=[(day, "1B"), (day, "Urology")],
                identity={"qualifications": qualifications([b])})
        if supervisor in people and row["3"] in people and level2_group(people[supervisor]) == 4 and level2_group(people[row["3"]]) == 4:
            add("subgroup_2b_3", "hard", "Two members of the 2B+3 subgroup cannot cover 2B and 3 together.",
                day, "2B/3", positions=[(day, "2B"), (day, "3")])
        if row["3"] in people and row["4"] in people and all(
                {"3", "4"}.issubset(parse_levels(people[row[level]])) for level in ("3", "4")):
            add("subgroup_3_4", "hard", "Two members of the 3+4 subgroup cannot cover 3 and 4 together.",
                day, "3/4", positions=[(day, "3"), (day, "4")])
        if uro_only and is_weekend_or_holiday(day, public_holidays) and active("urology_weekends"):
            soft_metrics["urology_weekends"] += 1
            add("urology_weekend", "soft", "A Urology-only surgeon works a weekend or public holiday.", day, "Urology", uro)

    for sid, current_days in all_calls.items():
        combined = sorted(current_days | {day for day in prior_calls.get(sid, set()) if day not in target_set})
        for index, earlier in enumerate(combined):
            for later in combined[index + 1:]:
                gap = (as_date(later) - as_date(earlier)).days
                if gap >= max(3, rules["spacing"].get("threshold", 7)):
                    break
                if later not in target_set:
                    continue
                positions = [(day, level) for day in (earlier, later) if day in target_set
                             for level, person in roster[day].items() if person == sid]
                if gap < 3:
                    add("minimum_rest", "hard", f"Calls on {earlier} and {later} are only {gap} calendar days apart.",
                        later, sid=sid, positions=positions, previous_day=earlier, gap=gap,
                        related_positions=person_positions(sid, {earlier, later}, include_prior=True),
                        identity={"minimum_days": 3})
                elif active("spacing"):
                    soft_metrics["spacing"] += 1
                    add("preferred_spacing", "soft", f"Calls on {earlier} and {later} are closer than the preferred {rules['spacing']['threshold']} days.",
                        later, sid=sid, previous_day=earlier, gap=gap, affected_positions=positions,
                        related_positions=person_positions(sid, {earlier, later}, include_prior=True),
                        identity={"preferred_days": rules["spacing"]["threshold"]})
        weekends = {weekend_key(day) for day in combined} - {None}
        current_weekends = {weekend_key(day) for day in current_days} - {None}
        if active("consecutive_weekends"):
            for weekend in sorted(current_weekends):
                preceding = (as_date(weekend) - timedelta(days=7)).isoformat()
                if preceding in weekends:
                    soft_metrics["consecutive_weekends"] += 1
                    implicated_days = {day for day in combined if weekend_key(day) in (preceding, weekend)}
                    add("successive_weekends", "soft", f"Calls occur on successive weekends starting {preceding} and {weekend}.",
                        weekend, sid=sid, previous_weekend=preceding,
                        affected_positions=person_positions(sid, implicated_days),
                        related_positions=person_positions(sid, implicated_days, include_prior=True))

    def cap(sid, actual_days, limit, label, code="monthly_cap", *, scope, role=None):
        limit = max(0, _integer(limit, len(target_days)))
        if len(actual_days) <= limit:
            return
        fixed_days = actual_days & fixed_call_days[sid]
        add(code, "hard", f"{label}: {len(actual_days)} calls exceeds the maximum of {limit}.",
            sid=sid, override=len(actual_days) <= len(fixed_days), actual=len(actual_days), limit=limit,
            affected_positions=person_positions(sid, actual_days, role), identity={"scope": scope})

    for key, members in cohort_memberships(surgeons, include_nlth=True).items():
        config_key = key[-1]
        default = _integer(config.get("max_calls_level1"), 10) if key == "G1" else len(target_days)
        limit = max_calls.get(config_key, default)
        for surgeon in members:
            sid = int(surgeon["id"])
            cap(sid, all_calls[sid], limit, f"{key} monthly limit", scope=key)
    exceptional_days = set()
    exceptional_positions = []
    shortfalls = []
    for sid, surgeon in people.items():
        levels = set(parse_levels(surgeon))
        group = level2_group(surgeon)
        if group == 1:
            actual = role_days[sid]["1A"]
            cap(sid, actual, max_calls.get("l2g1_1a", max_calls.get("l2g1_1ab", 4)), "2A-only individual 1A limit", "primary_individual_cap", scope="l2g1_1a", role="1A")
            exceptional_days.update((sid, day) for day in actual)
            exceptional_positions.extend((day, "1A") for day in actual)
        if group == 4:
            cap(sid, role_days[sid]["2B"], max_calls.get("l2g4_max_2b", 1), "2B+3 subgroup 2B limit", "subgroup_role_cap", scope="l2g4_max_2b", role="2B")
            cap(sid, role_days[sid]["3"], max_calls.get("l2g4_max_3", max_calls.get("3", len(target_days))), "2B+3 subgroup level-3 limit", "subgroup_role_cap", scope="l2g4_max_3", role="3")
        if {"3", "4"}.issubset(levels):
            for level in ("3", "4"):
                cap(sid, role_days[sid][level], max_calls.get(f"level34_max_{level}", max_calls.get(level, len(target_days))),
                    f"3+4 subgroup level-{level} limit", "subgroup_role_cap", scope=f"level34_max_{level}", role=level)
        if levels == {"Urology"}:
            cap(sid, role_days[sid]["Urology"], max_calls.get("urology_max", 6), "Urology-only maximum", "urology_cap", scope="urology_max", role="Urology")
            target = _integer(max_calls.get("urology_min"), 2, 0)
            actual = len(all_calls[sid])
            if actual < target:
                shortfalls.append({"surgeon_id": sid, "name": surgeon.get("name"), "kind": "urology", "target": target, "actual": actual, "shortfall": target - actual})
                if active("minimum_urology"):
                    soft_metrics["minimum_urology"] += target - actual
                    add("minimum_urology", "soft", f"Urology-only target shortfall: {actual} of {target} call days.",
                        sid=sid, actual=actual, target=target,
                        identity={"days": target_days, "assignments": assignments(person_positions(sid))})
        weekend_days = {day for day in all_calls[sid] if is_weekend_or_holiday(day, public_holidays)}
        if _flag(surgeon.get("nlth"), False):
            target = _integer(config.get("min_calls_nlth"), 3, 0)
            actual = len(all_calls[sid])
            if actual < target:
                shortfalls.append({"surgeon_id": sid, "name": surgeon.get("name"), "kind": "nlth", "target": target, "actual": actual, "shortfall": target - actual})
                if active("minimum_nlth"):
                    soft_metrics["minimum_nlth"] += target - actual
                    add("minimum_nlth", "soft", f"NLTH target shortfall: {actual} of {target} call days.",
                        sid=sid, actual=actual, target=target,
                        identity={"days": target_days, "assignments": assignments(person_positions(sid))})
        else:
            cap(sid, weekend_days, config.get("max_weekend_calls", 3), "Weekend/public-holiday limit", "weekend_cap", scope="max_weekend_calls")
    primary_total_limit = _integer(max_calls.get("l2g1_1a_total"), 8, 0)
    if len(exceptional_days) > primary_total_limit:
        add("primary_total_cap", "hard", f"2A-only surgeons cover {len(exceptional_days)} primary calls, exceeding the combined maximum of {primary_total_limit}.",
            positions=exceptional_positions, actual=len(exceptional_days), limit=primary_total_limit)

    cohorts = fairness_summary(roster, surgeons, target_days, availability, config)
    for cohort in cohorts:
        if active("fairness") and not cohort["within_target"]:
            soft_metrics["fairness"] += cohort["overflow"]
            add("fairness", "soft", f"{cohort['id']} adjusted range is {cohort['range']}; target is at most {cohort['target']}.",
                cohort=cohort["id"], actual=cohort["range"], target=cohort["target"],
                identity={"days": target_days, "members": [
                    {key: member[key] for key in ("id", "raw", "leave_credit", "manual_credit", "adjusted")}
                    for member in sorted(cohort["members"], key=lambda member: member["id"])],
                    "assignments": assignments(position for member in cohort["members"]
                                               for position in person_positions(member["id"]))})
        counts = []
        for member in cohort["members"]:
            count = sum(is_weekend_or_holiday(day, public_holidays) for day in all_calls[member["id"]])
            member["weekend_calls"] = count
            counts.append(count)
        cohort["weekend_range"] = max(counts) - min(counts) if counts else 0
        if active("weekend_balance") and cohort["weekend_range"]:
            soft_metrics["weekend_balance"] += cohort["weekend_range"]
            add("weekend_balance", "soft", f"{cohort['id']} weekend/public-holiday call range is {cohort['weekend_range']}.",
                cohort=cohort["id"], actual=cohort["weekend_range"],
                identity={"days": target_days, "members": [
                    {"id": member["id"], "weekend_calls": member["weekend_calls"]}
                    for member in sorted(cohort["members"], key=lambda member: member["id"])],
                    "assignments": assignments(position for member in cohort["members"]
                                               for position in person_positions(member["id"])
                                               if is_weekend_or_holiday(position[0], public_holidays))})
    if active("team_weekends"):
        team_dates = {surgeon.get("team"): set() for surgeon in people.values() if surgeon.get("team")}
        for sid, surgeon in people.items():
            if surgeon.get("team"):
                team_dates[surgeon["team"]].update(day for day in all_calls[sid] if is_weekend_or_holiday(day, public_holidays))
        values = [len(value) for value in team_dates.values()]
        spread = max(values) - min(values) if values else 0
        if spread:
            soft_metrics["team_weekends"] = spread
            add("team_weekend_distribution", "soft", f"Weekend/public-holiday team-presence range is {spread}.", actual=spread,
                identity={"days": target_days, "members": [
                    {"id": sid, "team": surgeon["team"]}
                    for sid, surgeon in sorted(people.items()) if surgeon.get("team")],
                    "assignments": assignments(position for sid, surgeon in people.items() if surgeon.get("team")
                                               for position in person_positions(sid)
                                               if is_weekend_or_holiday(position[0], public_holidays))})

    soft_metrics["no_call"] = len(soft_no_call_days)
    soft_breaches = [{"id": rule["id"], "label": rule["label"], "enabled": rule["enabled"],
                     "priority": rule["priority"], "weight": rule["weight"], "count": soft_metrics[rule["id"]]}
                    for rule in rules.values()]
    return {
        "issues": issues,
        "coverage": {"required": required_total, "filled": covered_total,
                     "empty": required_total - covered_total, "vacancies": vacancies, "daily": daily_coverage},
        "cohorts": cohorts, "shortfalls": shortfalls, "soft_breaches": soft_breaches,
        "summary": {
            "hard_violations": sum(issue["severity"] == "hard" for issue in issues),
            "soft_violations": sum(issue["severity"] == "soft" for issue in issues),
            "override_violations": sum(issue["override"] for issue in issues),
            "vacancies": required_total - covered_total,
            "fairness_met": all(cohort["within_target"] for cohort in cohorts),
            "calls": sum(len(value) for value in all_calls.values()),
        },
    }
