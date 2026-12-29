"""Build team duty rosters from published calls and team-specific assignments."""

import calendar
import hashlib
import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from ortools.sat.python import cp_model
from sqlalchemy import text

from helper import get_db, json_cast, parse_call_levels


CALL_LEVELS = ("1A", "1B", "Urology", "2A", "2B", "3", "4")
GROUPS = {"junior": "Level 1–2", "senior": "Level 3+"}
KINDS = {
    "leave": "Leave",
    "post": "Post-call rest",
    "comp": "Compensatory leave",
    "duty": "Team duty",
}
SESSIONS = {"AM": ("AM",), "PM": ("PM",), "Full day": ("AM", "PM")}
REPEATS = {"once": "One date", "weekly": "Weekly", "monthly": "Monthly by date",
           "nth": "Monthly by weekday"}
PREFERENCES = {"prefer": "Preferred", "allow": "Allowed", "avoid": "Avoid"}
WEEKDAYS = tuple(calendar.day_name)


def empty_roster():
    return {
        "settings": {
            "rest_slots": ["1A", "1B", "2A", "2B"],
            "rest_session": "PM",
            "rest_skip": [],
            "weekdays": ["allow"] * 7,
            "minimums": dict.fromkeys(GROUPS, 0),
        },
        "columns": [
            {"id": "rounds", "name": "Rounds / NLTH"},
            {"id": "procedures", "name": "Procedures"},
        ],
        "extras": {},
        "profiles": {},
        "targets": {},
        "entries": {},
    }


def load_roster(team):
    row = get_db().execute(text(
        "SELECT revision, roster_data FROM team_duty_rosters WHERE team = :team"
    ), {"team": team}).mappings().fetchone()
    if row is None:
        return 0, empty_roster()
    data = row["roster_data"]
    return row["revision"], json.loads(data) if isinstance(data, str) else data


def save_roster(team, revision, state):
    db = get_db()
    if revision == 0:
        statement = f"""
            INSERT INTO team_duty_rosters (team, revision, roster_data)
            VALUES (:team, 1, {json_cast('data')})
            ON CONFLICT (team) DO NOTHING
        """
    else:
        statement = f"""
            UPDATE team_duty_rosters
            SET revision = revision + 1, roster_data = {json_cast('data')}
            WHERE team = :team AND revision = :revision
        """
    result = db.execute(text(statement), {
        "team": team, "revision": revision, "data": json.dumps(state),
    })
    if result.rowcount != 1:
        raise ValueError("This roster was updated in another session. Reload and try again.")
    db.commit()


def month_days(month):
    return [month.replace(day=day) for day in range(1, calendar.monthrange(month.year, month.month)[1] + 1)]


def occurs_on(entry, day):
    key = day.isoformat()
    if key < entry["date"] or (entry.get("end") and key > entry["end"]) or key in entry.get("skips", ()):
        return False
    start = date.fromisoformat(entry["date"])
    if entry["repeat"] == "weekly":
        return day.weekday() == start.weekday()
    if entry["repeat"] == "monthly":
        return day.day == start.day
    if entry["repeat"] == "nth":
        return day.weekday() == start.weekday() and (day.day - 1) // 7 == (start.day - 1) // 7
    return day == start


def roster_members(team, surgeons, state, days):
    directory = {}
    for surgeon in surgeons:
        member_id = str(surgeon["id"])
        levels = set(parse_call_levels(surgeon["call_levels"]))
        group = None
        if levels & {"3", "4"}:
            group = "senior"
        elif levels & {"1A", "1B", "2A", "2B"}:
            group = "junior"
        profile = state["profiles"].get(member_id, {})
        directory[member_id] = {
            "id": member_id, "name": surgeon["name"], "group": profile.get("group", group),
            "on_team": surgeon["team"] == f"Team {team}", "extra": False,
        }
    for member_id, extra in state["extras"].items():
        directory[member_id] = {"id": member_id, **extra, "on_team": True, "extra": True}
    for member in directory.values():
        member["weekdays"] = state["profiles"].get(member["id"], {}).get("weekdays", ["inherit"] * 7)
        member["in_month"] = member["on_team"] and any(active_on(member, day) for day in days)
    return directory


def active_on(member, day):
    if not member["on_team"]:
        return False
    key = day.isoformat()
    return key >= member.get("start", "") and (not member.get("archived") or key < member["archived"])


def build_month(team, month, state, surgeons, availability, published, previous):
    days = month_days(month)
    directory = roster_members(team, surgeons, state, days)
    members = sorted((person for person in directory.values() if person["in_month"]),
                     key=lambda person: (person["name"].casefold(), person["id"]))
    roster_ids = {person["id"] for person in members}
    by_name = defaultdict(list)
    by_name_lower = defaultdict(list)
    for member_id, person in directory.items():
        if not person["extra"]:
            name = person["name"].strip()
            by_name[name].append(member_id)
            by_name_lower[name.casefold()].append(member_id)
    unmatched_calls = set()
    settings = state["settings"]
    columns = {col["id"]: col["name"] for col in state["columns"]}

    def call_members(source, day):
        raw = source.get(day.isoformat())
        if not isinstance(raw, dict):
            return {}
        calls = {}
        for slot in CALL_LEVELS:
            value = raw.get(slot)
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                continue
            value = str(value).strip()
            matches = by_name.get(value) or by_name_lower.get(value.casefold(), ())
            if len(matches) == 1:
                member_id = matches[0]
            elif not matches and value.isdecimal() and value in directory:
                member_id = value
            else:
                if value and value != "-1":
                    unmatched_calls.add(value)
                continue
            if member_id in roster_ids and not directory[member_id]["extra"]:
                calls[slot] = member_id
        return calls

    external_leave = defaultdict(dict)
    for member_id in roster_ids:
        for request in availability.get(int(member_id), ()) if member_id.isdecimal() else ():
            kind = request["request_type"]
            if kind in ("unavailable", "study_leave"):
                leave = external_leave[str(request["date"])[:10]]
                if kind == "study_leave":
                    leave[member_id] = "Study leave"
                else:
                    leave.setdefault(member_id, "Unavailable")
    totals = defaultdict(set)
    duty_counts = Counter()
    assigned_names = {person["id"]: person["name"] for person in members}
    rows = []
    previous_calls = call_members(previous, days[0] - timedelta(days=1))
    for day in days:
        day_key = day.isoformat()
        active = {person["id"]: person for person in members if active_on(person, day)}
        calls = {slot: member_id for slot, member_id in call_members(published, day).items()
                 if member_id in active}
        appointments = []
        for entry_id, entry in state["entries"].items():
            if occurs_on(entry, day):
                member_id = entry["member"]
                person = directory.get(member_id)
                if person and person["extra"] and member_id not in active:
                    continue
                if entry["repeat"] != "once" and member_id not in active:
                    continue
                appointments.append({
                    **entry, "id": entry_id,
                    "name": person["name"] if person else entry["name"],
                    "label": columns[entry["column"]] if entry["kind"] == "duty" else KINDS[entry["kind"]],
                })
        for member_id, label in external_leave[day_key].items():
            if member_id in active:
                appointments.append({"member": member_id, "name": active[member_id]["name"],
                                     "kind": "leave", "session": "Full day", "label": label, "source": "request"})

        if day.weekday() not in settings["rest_skip"]:
            eligible = {member_id for slot, member_id in previous_calls.items() if slot in settings["rest_slots"]}
            for member_id in sorted(eligible):
                person = active.get(member_id)
                if not person or person["group"] != "junior":
                    continue
                session = settings["rest_session"]
                manual = any(item["member"] == member_id and item["kind"] == "post" and item["session"] == session
                             for item in appointments)
                if not manual:
                    appointments.append({"member": member_id, "name": person["name"], "kind": "post",
                                         "session": session, "label": KINDS["post"], "source": "call"})
        previous_calls = calls

        busy = defaultdict(list)
        absent = set()
        for member_id in set(calls.values()):
            for session in SESSIONS["Full day"]:
                busy[(member_id, session)].append("Published call")
        for item in appointments:
            member_id, kind = item["member"], item["kind"]
            for session in SESSIONS[item["session"]]:
                busy[(member_id, session)].append(item["label"])
                if kind != "duty":
                    absent.add((member_id, session))
                if kind in ("post", "comp"):
                    totals[(member_id, kind)].add((day_key, session))
        manpower = {
            group: {
                session: sum(person["group"] == group and (person["id"], session) not in absent
                             for person in active.values())
                for session in SESSIONS["Full day"]
            }
            for group in GROUPS
        }
        conflicts = defaultdict(list)
        for (member_id, session), labels in busy.items():
            if len(labels) > 1:
                name = directory.get(member_id, {}).get("name", member_id)
                conflicts[member_id].append(f"{name} {session}: {' + '.join(labels)}")

        for item in appointments:
            item["conflicts"] = conflicts.get(item["member"], [])
            if item["kind"] == "duty" and item["conflicts"]:
                item["alternatives"] = [
                    person["name"] for person in active.values()
                    if all((person["id"], session) not in busy for session in SESSIONS[item["session"]])
                ]
        leave = [item for item in appointments if item["kind"] == "leave"]
        rest = [item for item in appointments if item["kind"] in ("post", "comp")]
        duties = {column: [item for item in appointments if item.get("column") == column] for column in columns}
        for column, assignments in duties.items():
            for item in assignments:
                member_id = item["member"]
                duty_counts[member_id, column] += 1
                assigned_names[member_id] = item["name"]
        rows.append({"date": day, "key": day_key, "calls": calls, "leave": leave, "rest": rest, "duties": duties,
                     "manpower": manpower, "busy": busy, "active": active, "conflicts": conflicts})

    month_targets = state["targets"].get(month.strftime("%Y-%m"), {})
    for person in members:
        member_id = person["id"]
        person["target"] = month_targets.get(member_id, {"post": 0, "comp": 0})
        person["totals"] = {kind: len(totals[(member_id, kind)]) for kind in ("post", "comp")}
    duty_tracker = [
        {"name": name, "counts": {column: duty_counts[member_id, column] for column in columns}}
        for member_id, name in sorted(assigned_names.items(), key=lambda item: (item[1].casefold(), item[0]))
    ]
    return {"members": members, "directory": directory, "rows": rows,
            "unmatched_calls": sorted(unmatched_calls), "duty_tracker": duty_tracker}


def staffing_penalty(model, choices, staffing, limit, team_size, name):
    """Cap leave and charge more for each additional person away in the same session."""
    losses = [model.NewBoolVar(f"{name}_{index}") for index in range(min(limit, len(choices)))]
    model.Add(sum(choices) == sum(losses))
    for earlier, later in zip(losses, losses[1:]):
        model.AddImplication(later, earlier)
    return sum((team_size - staffing + index) * loss for index, loss in enumerate(losses, start=1))


def plan_comp_leave(roster, settings):
    """Fill targets, balance staffing by level and across the team, then prefer weekdays."""
    model = cp_model.CpModel()
    remaining = {person["id"]: max(0, person["target"]["comp"] - person["totals"]["comp"])
                 for person in roster["members"]}
    capacity = defaultdict(list)
    by_person = defaultdict(list)
    candidates = []
    for row in roster["rows"]:
        weekday = row["date"].weekday()
        for member_id, person in row["active"].items():
            group = person["group"]
            if remaining[member_id] == 0 or group not in GROUPS:
                continue
            preference = person["weekdays"][weekday]
            if preference == "inherit":
                preference = settings["weekdays"][weekday]
            if preference == "avoid":
                continue

            per_day = []
            for session, slots in SESSIONS.items():
                units = len(slots)
                if units > remaining[member_id]:
                    continue
                if any((member_id, slot) in row["busy"] or
                       row["manpower"][group][slot] <= settings["minimums"][group] for slot in slots):
                    continue
                choice = model.NewBoolVar(f"leave_{len(candidates)}")
                for slot in slots:
                    capacity[(row["key"], group, slot)].append(choice)
                by_person[member_id].append(units * choice)
                per_day.append(choice)
                candidates.append((choice, row["key"], member_id, session, units, preference == "prefer"))
            if per_day:
                model.AddAtMostOne(per_day)

    for member_id, choices in by_person.items():
        model.Add(sum(choices) <= remaining[member_id])
    rows_by_key = {row["key"]: row for row in roster["rows"]}
    team_size = len(roster["members"])
    combined_capacity = defaultdict(list)
    penalties = []
    for (day, group, session), choices in capacity.items():
        headcount = rows_by_key[day]["manpower"][group][session]
        spare = headcount - settings["minimums"][group]
        penalties.append(staffing_penalty(model, choices, spare, spare, team_size,
                                          f"loss_{day}_{group}_{session}"))
        combined_capacity[day, session].extend(choices)

    for (day, session), choices in combined_capacity.items():
        counts = rows_by_key[day]["manpower"]
        headcount = sum(counts[group][session] for group in GROUPS)
        spare = sum(max(0, counts[group][session] - settings["minimums"][group]) for group in GROUPS)
        penalties.append(staffing_penalty(model, choices, headcount, spare, team_size,
                                          f"loss_{day}_team_{session}"))

    entries = []
    if candidates:
        filled = sum(units * choice for choice, _, _, _, units, _ in candidates)
        preferred = sum(units * choice for choice, _, _, _, units, prefer in candidates if prefer)
        full_days = sum(choice for choice, _, _, _, units, _ in candidates if units == 2)
        max_units = sum(remaining.values())
        # Each half-day incurs at most team_size points in each of the two staffing costs.
        preference_weight = max_units + 1
        coverage_weight = (max_units + 1) * preference_weight
        fill_weight = (2 * team_size * max_units + 1) * coverage_weight
        model.Maximize(filled * fill_weight + preferred * preference_weight
                       - sum(penalties) * coverage_weight + full_days)
        solver = cp_model.CpSolver()
        solver.parameters.max_deterministic_time = 1.0
        solver.parameters.max_time_in_seconds = 8.0
        solver.parameters.num_search_workers = 1
        status = solver.Solve(model)
        if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            for choice, day, member_id, session, units, _ in candidates:
                if solver.Value(choice):
                    entries.append({"member": member_id, "session": session, "date": day})
                    remaining[member_id] -= units
    unplaced = {member_id: units for member_id, units in remaining.items() if units}
    return entries, unplaced


def comp_plan_key(revision, roster, settings, entries):
    # Include inputs so republishing or an availability change invalidates a preview.
    days = [{"date": row["key"], "manpower": row["manpower"], "calls": row["calls"],
             "busy": sorted(row["busy"].items())} for row in roster["rows"]]
    payload = json.dumps([revision, settings, roster["members"], days, entries], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def comp_preview(roster, entries, unplaced, token):
    final_counts = Counter()
    for item in entries:
        group = roster["directory"][item["member"]]["group"]
        for session in SESSIONS[item["session"]]:
            final_counts[(item["date"], group, session)] += 1
    days = {row["key"]: row for row in roster["rows"]}
    return {
        "entries": [
            {**item, "name": roster["directory"][item["member"]]["name"],
             "before": days[item["date"]]["manpower"],
             "manpower": {
                 group: {session: count - final_counts[(item["date"], group, session)]
                         for session, count in counts.items()}
                 for group, counts in days[item["date"]]["manpower"].items()
             }}
            for item in entries
        ],
        "unplaced": [(roster["directory"][member_id]["name"], units) for member_id, units in unplaced.items()],
        "token": token,
    }


def make_entry(member, kind, session, day, column=None, repeat="once", end=None):
    return {"member": member["id"], "name": member["name"], "kind": kind, "session": session,
            "date": day, "column": column, "repeat": repeat, "end": end, "skips": []}


def choice(value, options, label):
    if value not in options:
        raise ValueError(f"Choose a valid {label}.")
    return value


def required_text(value, label):
    value = value.strip()
    if not value or len(value) > 80:
        raise ValueError(f"Enter a {label} between 1 and 80 characters.")
    return value


def number(value, max_value, label, scale=1):
    try:
        count = Decimal(value or "0") * scale
        if not count.is_finite() or count != count.to_integral_value() or not 0 <= count <= max_value:
            raise ValueError
        return int(count)
    except (InvalidOperation, ValueError):
        raise ValueError(f"Enter a valid {label}.") from None


def form_date(value):
    try:
        day = date.fromisoformat(value)
        if not 1900 <= day.year <= 9998:
            raise ValueError
        return day
    except ValueError:
        raise ValueError("Enter a valid date.") from None


def edit_roster(state, roster, month, action, form):
    """Validate and apply one editor action to the team document."""
    get = form.get
    if action == "settings":
        state["settings"] = {
            "rest_session": choice(get("rest_session"), ("AM", "PM"), "rest session"),
            "rest_skip": [index for index in range(7) if str(index) in form.getlist("rest_skip")],
            "rest_slots": [slot for slot in CALL_LEVELS if slot in form.getlist("rest_slots")],
            "weekdays": [choice(get(f"weekday_{index}"), PREFERENCES, "weekday preference") for index in range(7)],
            "minimums": {group: number(get(f"minimum_{group}"), 999, "minimum manpower") for group in GROUPS},
        }
    elif action == "targets":
        values = {}
        for person in roster["members"]:
            member_id = person["id"]
            values[member_id] = {
                "post": number(get(f"post_{member_id}"), 62, "post-call half-day target"),
                "comp": number(get(f"comp_{member_id}"), 62, "compensatory leave target", scale=2),
            }
        state["targets"].setdefault(month.strftime("%Y-%m"), {}).update(values)
    elif action == "profile":
        member_id = choice(get("member"), {person["id"] for person in roster["members"]}, "team member")
        group = choice(get("group"), {*GROUPS, "default"}, "manpower level")
        weekdays = [choice(get(f"weekday_{index}"), {*PREFERENCES, "inherit"}, "weekday preference")
                    for index in range(7)]
        if member_id in state["extras"] and group == "default":
            raise ValueError("Choose a manpower level for this duty-only surgeon.")
        if member_id in state["extras"]:
            state["extras"][member_id]["group"] = group
        state["profiles"][member_id] = {"weekdays": weekdays}
        if group != "default" and member_id not in state["extras"]:
            state["profiles"][member_id]["group"] = group
    elif action == "add_member":
        name = required_text(get("name", ""), "surgeon name")
        start = form_date(get("start", ""))
        if any(person["on_team"] and active_on(person, start) and person["name"].casefold() == name.casefold()
               for person in roster["directory"].values()):
            raise ValueError("A team member with that name is already active.")
        state["extras"][f"duty-{uuid4().hex}"] = {
            "name": name, "group": choice(get("group"), GROUPS, "manpower level"),
            "start": start.isoformat(), "archived": None,
        }
    elif action == "archive":
        member_id = choice(get("member"), state["extras"], "duty-only surgeon")
        member = state["extras"][member_id]
        archive_date = form_date(get("archive_date", "")).isoformat()
        if archive_date < member["start"]:
            raise ValueError("Archive date must be on or after the surgeon’s start date.")
        member["archived"] = archive_date
    elif action == "column":
        name = required_text(get("name", ""), "column name")
        column_id = get("column")
        columns = state["columns"]
        if any(col["id"] != column_id and col["name"].casefold() == name.casefold() for col in columns):
            raise ValueError("A column with that name already exists.")
        if not column_id:
            columns.append({"id": uuid4().hex, "name": name})
        else:
            column_id = choice(column_id, {col["id"] for col in columns}, "duty column")
            index = next(index for index, col in enumerate(columns) if col["id"] == column_id)
            position = choice(get("position"), ("earlier", "same", "later"), "column position")
            columns[index]["name"] = name
            offset = {"earlier": -1, "same": 0, "later": 1}[position]
            if 0 <= index + offset < len(columns):
                columns[index], columns[index + offset] = columns[index + offset], columns[index]
    else:
        edit_assignment(state, roster, month, action, form)


def edit_assignment(state, roster, month, action, form):
    entries = state["entries"]
    get = form.get
    entry_id = get("entry")
    original = entries.get(entry_id)
    occurrence = form_date(get("occurrence", ""))
    if occurrence.replace(day=1) != month:
        raise ValueError("Choose a date in the displayed month.")
    if entry_id and (not original or not occurs_on(original, occurrence)):
        raise ValueError("This assignment has changed. Reload and try again.")
    scope = choice(get("scope", "once"), ("once", "future", "series"), "edit scope")
    if action == "delete":
        if not original:
            raise ValueError("Choose an assignment to remove.")
        if original["repeat"] == "once" or scope == "series":
            del entries[entry_id]
        elif scope == "future":
            original["end"] = (occurrence - timedelta(days=1)).isoformat()
        else:
            original.setdefault("skips", []).append(occurrence.isoformat())
        return
    choice(action, ("assignment",), "roster action")
    kind = choice(get("kind"), KINDS, "assignment type")
    member = roster["directory"].get(get("member"))
    start = form_date(get("date", ""))
    if not member or not active_on(member, start):
        raise ValueError("Choose a team member active on the assignment date.")
    if not original and start.replace(day=1) != month:
        raise ValueError("Start the assignment in the displayed month.")
    repeat = choice(get("repeat"), REPEATS, "repeat pattern") if kind == "duty" else "once"
    if original and original["repeat"] != "once" and scope != "series":
        if start.replace(day=1) != month:
            raise ValueError("Choose a date in the displayed month.")
        if scope == "future" and start < occurrence:
            raise ValueError("Start future changes on or after the selected occurrence.")
        if scope == "once":
            repeat = "once"
    end = form_date(get("end")).isoformat() if repeat != "once" and get("end") else None
    if end and end < start.isoformat():
        raise ValueError("The repeat end date must be on or after the start date.")
    session = choice(get("session"), ("AM", "PM") if kind == "post" else SESSIONS, "session")
    column = choice(get("duty_column"), {col["id"] for col in state["columns"]}, "duty column") if kind == "duty" else None
    entry = make_entry(member, kind, session, start.isoformat(), column, repeat, end)
    if original and original["repeat"] != "once":
        if scope == "once":
            original.setdefault("skips", []).append(occurrence.isoformat())
        elif scope == "future":
            entry["skips"] = [key for key in original.get("skips", []) if key >= occurrence.isoformat()]
            original["end"] = (occurrence - timedelta(days=1)).isoformat()
        else:
            entry["skips"] = original.get("skips", [])
    update_id = entry_id if original and (original["repeat"] == "once" or scope == "series") else uuid4().hex
    entries[update_id] = entry
