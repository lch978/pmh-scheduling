"""The public request editor and its shared cohort availability calendar."""

import datetime as dt
import json
from collections import defaultdict
from zoneinfo import ZoneInfo

import holidays
from flask import flash, jsonify, redirect, render_template, request, url_for
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

import helper as h
from scheduling_rules import LEAVE_TYPES


REQUEST_LABELS = {
    "unavailable": "Unavailable",
    "no_call": "No call",
    "study_leave": "Study leave",
}
COHORT_LABELS = {
    "g1": "G1 · Primary calls",
    "g2": "G2 · Level 2",
    "g3": "G3 · Level 3 and 2B+3",
    "g4": "G4 · Level 4 and 3+4",
}


def _hong_kong_now():
    # The existing deadline helper compares local wall times.
    return dt.datetime.now(ZoneInfo("Asia/Hong_Kong")).replace(tzinfo=None)


def _next_month(month):
    return (month + dt.timedelta(days=32)).replace(day=1)


def _period(values, default):
    try:
        month = dt.date(int(values["year"]), int(values["month"]), 1)
        if month.year == 9999 and month.month == 12:
            return default
        return month
    except (KeyError, TypeError, ValueError, OverflowError):
        return default


def _surgeon_id(value):
    try:
        sid = int(value)
    except (ValueError, TypeError):
        return None
    return sid if sid > 0 else None


def _return_to_month(month, sid=None, cohort=None, panel=None):
    return redirect(url_for("availability", year=month.year, month=month.month,
                            surgeon_id=sid, cohort=cohort, panel=panel))


def _iso_date(value):
    if not isinstance(value, str):
        raise ValueError("Use valid calendar dates.")
    try:
        day = dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError("Use valid calendar dates.") from None
    if day.isoformat() != value:
        raise ValueError("Use valid calendar dates.")
    return day


def _json_list(value, empty_message):
    try:
        items = json.loads(value)
    except (TypeError, ValueError):
        raise ValueError(empty_message) from None
    if not isinstance(items, list) or not items:
        raise ValueError(empty_message)
    return items


def _lock_surgeon(connection, sid):
    # Serialise changes to leave and its automatic no-call for the same surgeon.
    lock = " FOR UPDATE" if connection.dialect.name == "postgresql" else ""
    present = connection.execute(text("SELECT id FROM surgeons WHERE id=:sid" + lock),
                                 {"sid": sid}).scalar_one_or_none()
    if present is None:
        raise ValueError("Choose a current surgeon.")


def _save_days(sid, request_type, dates):
    with h.ENGINE.begin() as connection:
        _lock_surgeon(connection, sid)
        connection.execute(text(
            "INSERT INTO surgeon_availability (surgeon_id, request_type, date) "
            "SELECT :sid, :kind, :day WHERE NOT EXISTS ("
            "SELECT 1 FROM surgeon_availability "
            "WHERE surgeon_id=:sid AND request_type=:kind AND date=:day)"
        ), [{"sid": sid, "kind": request_type, "day": day} for day in dates])


def _saved_requests(sid):
    if sid is None:
        return {}, []
    grouped = defaultdict(set)
    automatic = []
    for item in h.get_availability_requests(surgeon_id=sid).get(sid, []):
        if not item.get("automatic") and item["request_type"] in REQUEST_LABELS:
            grouped[item["request_type"]].add(item["date"])
        for source in item.get("sources", item.get("derived_sources", [])):
            automatic.append({
                "date": item["date"],
                "source_date": source["date"],
                "source_type": source["request_type"],
                "also_explicit": not bool(item.get("automatic")),
            })
    return {kind: h.group_dates(days) for kind, days in grouped.items()}, automatic


def _surgeon_teams(surgeons):
    """Keep the former request grid's call-level order within each team."""
    levels = ("1A", "1B", "2A", "2B", "3", "4")
    rank_by_level = {level: index for index, level in enumerate(levels)}
    teams = defaultdict(list)
    for surgeon in surgeons:
        teams[(surgeon.get("team") or "").strip()].append(surgeon)

    def order(surgeon):
        assigned_levels = h.parse_call_levels(surgeon.get("call_levels"))
        rank = min((rank_by_level.get(level, len(levels)) for level in assigned_levels), default=len(levels))
        return rank, surgeon["name"].casefold()

    return [(team, sorted(teams[team], key=order))
            for team in sorted(teams, key=lambda name: (not name, name.casefold()))]


def register_request_calendar(app, is_admin_authenticated):
    @app.get("/cohort_availability")
    def cohort_availability():
        # Keep bookmarks to the former standalone availability page working.
        month = _period(request.args, _hong_kong_now().date().replace(day=1))
        return _return_to_month(month, _surgeon_id(request.args.get("surgeon_id")),
                                request.args.get("cohort"))

    @app.get("/cohort_availability_data")
    def cohort_availability_data():
        start_raw = request.args.get("start")
        end_raw = request.args.get("end")
        if not start_raw or not end_raw:
            return jsonify(error="Missing start or end date"), 400
        try:
            start = dt.date.fromisoformat(start_raw[:10])
            end = dt.date.fromisoformat(end_raw[:10])
        except ValueError:
            return jsonify(error="Invalid date range"), 400
        if end <= start:
            return jsonify(error="Invalid range: end must be after start"), 400
        if (end - start).days > 400:
            return jsonify(error="Date range too large"), 400
        payload = h.build_cohort_availability_calendar(start_date=start, end_date=end)
        public_holidays = holidays.HK(years=range(start.year, end.year + 1))
        payload.update(start=start.isoformat(), end=end.isoformat(), holidays={
            day.isoformat(): label for day, label in public_holidays.items() if start <= day < end
        })
        return jsonify(payload)

    @app.route("/availability", methods=["GET", "POST"])
    def availability():
        now = _hong_kong_now()
        upcoming = _next_month(now.date().replace(day=1))
        values = request.form if request.method == "POST" else request.args
        month = _period(values, upcoming)
        sid = _surgeon_id(values.get("surgeon_id"))
        cohort = values.get("cohort")
        if cohort not in COHORT_LABELS:
            cohort = None
        deadline, passed = h.is_unavail_deadline_passed(now=now)
        blocked = bool(deadline and passed and not is_admin_authenticated())
        upcoming_label = upcoming.strftime("%B %Y")

        if request.method == "POST":
            try:
                kind = values.get("request_type")
                if sid is None or kind not in REQUEST_LABELS:
                    raise ValueError("Choose a surgeon and request type.")
                dates = sorted({_iso_date(value) for value in _json_list(
                    values.get("selected_dates"), "Select at least one date."
                )})
                if blocked and any(day.replace(day=1) == upcoming for day in dates):
                    raise ValueError(f"Requests for {upcoming_label} are closed. Later months remain open.")
                _save_days(sid, kind, dates)
                flash("Request submitted.", "success")
            except ValueError as error:
                flash(str(error), "error")
            except SQLAlchemyError:
                flash("Could not save the request. Please try again.", "error")
            return _return_to_month(month, sid, cohort)

        surgeons = h.get_all_surgeons()
        selected_surgeon = next((surgeon for surgeon in surgeons if surgeon["id"] == sid), None)
        if selected_surgeon is None:
            sid = None
        if cohort is None:
            cohort = next((group["key"] for group in h.get_g1_g4_cohorts(surgeons)
                           if any(member["id"] == sid for member in group["members"])), "g1")
        events, automatic = _saved_requests(sid)
        state = {
            "month": month.isoformat()[:7], "today": now.date().isoformat(),
            "surgeonId": sid, "cohort": cohort,
            "closedMonth": upcoming.isoformat()[:7] if blocked else None,
            "events": events, "automatic": automatic, "labels": REQUEST_LABELS,
        }
        return render_template(
            "availability.html", surgeon_teams=_surgeon_teams(surgeons),
            selected_surgeon=selected_surgeon, selected_surgeon_id=sid,
            events=events, automatic_no_calls=automatic, calendar_state=state,
            cohorts=COHORT_LABELS, request_labels=REQUEST_LABELS,
            year=month.year, month=month.month, saved_panel=values.get("panel") == "saved",
            deadline_dt=deadline, deadline_passed=passed, deadline_blocked=blocked,
            deadline_next_month_label=upcoming_label,
        )

    @app.post("/delete_availability")
    def delete_availability():
        values = request.form
        month = _period(values, _next_month(_hong_kong_now().date().replace(day=1)))
        sid = _surgeon_id(values.get("surgeon_id"))
        cohort = values.get("cohort")
        try:
            if sid is None:
                raise ValueError("Choose a surgeon.")
            ranges, automatic = [], []
            for item in _json_list(values.get("delete_requests"), "Select a saved request to remove."):
                if not isinstance(item, dict) or not isinstance(item.get("reqType"), str):
                    raise ValueError("Choose a saved request type.")
                start, end = _iso_date(item.get("start")), _iso_date(item.get("end"))
                if item["reqType"] == "automatic":
                    source = item.get("sourceType")
                    if (not isinstance(source, str) or source not in LEAVE_TYPES
                            or start != end or start == dt.date.max):
                        raise ValueError("Choose a single automatic no-call day before leave.")
                    automatic.append((start + dt.timedelta(days=1), source))
                elif item["reqType"] in REQUEST_LABELS and end >= start:
                    ranges.append({"kind": item["reqType"], "start": start, "end": end})
                else:
                    raise ValueError("Choose a valid request type and range.")
            with h.ENGINE.begin() as connection:
                _lock_surgeon(connection, sid)
                removed = sum(h.delete_availability_requests(connection, sid, **item) for item in ranges)
                removed += sum(h.remove_automatic_no_call(connection, sid, day, source)
                               for day, source in automatic)
            if removed:
                flash("Selected requests removed.", "success")
            else:
                flash("Those requests were already removed.", "warning")
        except ValueError as error:
            flash(str(error), "error")
        except SQLAlchemyError:
            flash("Could not remove the requests. Please try again.", "error")
        return _return_to_month(month, sid, cohort, "saved")
