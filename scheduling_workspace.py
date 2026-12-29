"""Application workflow for the local scheduling workspace.

GET endpoints never seed versions or initialize schema. Changes to the connected
Supabase database happen only through explicit authenticated save actions.
"""
import calendar
import datetime as dt
from io import BytesIO
import json
from queue import Empty, SimpleQueue
import re
import threading
import time
import uuid
from zoneinfo import ZoneInfo

import holidays
from flask import Response, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from sqlalchemy import text

import helper as h
import scheduling_rules as rules
from call_list_import import ImportChoices, read_call_list

LEVELS = ['1A', '1B', 'Urology', '2A', '2B', '3', '4']


def _month(data):
    if not hasattr(data, 'get'):
        raise ValueError('Request data must be an object.')
    try:
        year, month = int(data.get('year')), int(data.get('month'))
        if not 1970 <= year <= 2200 or not 1 <= month <= 12:
            raise ValueError
        return year, month
    except (TypeError, ValueError):
        raise ValueError('Choose a valid year and month.') from None


def _days(year, month):
    return [dt.date(year, month, day).isoformat()
            for day in range(1, calendar.monthrange(year, month)[1] + 1)]


def _coerce_assignments(assignments, surgeons, *, fixed=False):
    if not isinstance(assignments, dict):
        raise ValueError('Each date must contain a duty-to-surgeon mapping.')
    ids = {int(s['id']) for s in surgeons}
    names = {s['name']: int(s['id']) for s in surgeons}
    output = {}
    for level, value in assignments.items():
        if not isinstance(level, str):
            raise ValueError('Duty names must be text.')
        if level.startswith('__'):
            continue
        if level not in LEVELS:
            raise ValueError(f'Unknown duty: {level}.')
        if value in (None, ''):
            output[level] = None
            continue
        if isinstance(value, bool):
            raise ValueError('Invalid surgeon identifier.')
        try:
            sid = int(value)
        except (ValueError, TypeError):
            sid = names.get(str(value))
        if sid == -1:
            output[level] = -1 if fixed else None
        elif sid in ids:
            output[level] = sid
        else:
            raise ValueError(f'Unknown surgeon for {level}; select a current surgeon.')
    return output


def _schedule_ids(schedule, surgeons, year, month, *, fixed=False):
    if not isinstance(schedule, dict):
        raise ValueError('Schedule must be a date-to-duty mapping.')
    dates = set(_days(year, month))
    output = {}
    for day, assignments in schedule.items():
        if str(day).startswith('__'):
            continue
        if day not in dates:
            raise ValueError('All schedule dates must belong to the selected month.')
        output[day] = _coerce_assignments(assignments, surgeons, fixed=fixed)
    if not fixed:
        output = {day: {level: output.get(day, {}).get(level) for level in LEVELS}
                  for day in sorted(dates)}
    return output


def _names(schedule, surgeons):
    names = {int(s['id']): s['name'] for s in surgeons}
    return {day: {level: names.get(sid) for level, sid in assignments.items()}
            for day, assignments in schedule.items()}


def insert_version(db, year, month, schedule, name, publish=False, *, background=False):
    """Allocate version numbers in the same transaction as a manual or worker save."""
    params = {'y': year, 'm': month, 'data': json.dumps(schedule), 'published': publish}
    if db.dialect.name == 'postgresql':
        db.execute(text("SELECT pg_advisory_xact_lock(167406, :period)"),
                   {'period': year * 100 + month})
    # SQLite serializes writes. Keeping MAX inside the INSERT avoids a read/write race.
    row = db.execute(text(
        'INSERT INTO saved_schedule_versions (year,month,version,version_name,schedule_data,published) '
        f'SELECT :y,:m,COALESCE(MAX(version),0)+1,:name,{h.json_cast("data")},:published '
        'FROM saved_schedule_versions WHERE year=:y AND month=:m RETURNING id,version'),
        dict(params, name=name)).mappings().one()
    if not name:
        name = f"v{row['version']}"
        if background:
            name = 'Background draft · ' + name
        db.execute(text('UPDATE saved_schedule_versions SET version_name=:name WHERE id=:id'),
                   {'name': name, 'id': row['id']})
    return row['version'], row['id'], name


def _versions(year, month):
    rows = h.get_db().execute(text(
        'SELECT id, version, version_name, published FROM saved_schedule_versions '
        'WHERE year=:y AND month=:m ORDER BY version DESC'),
        {'y': year, 'm': month}).mappings().all()
    return [{'version': int(row['version']), 'version_id': row['id'],
             'name': row.get('version_name') or f"v{row['version']}",
             'published': bool(row['published'])} for row in rows]


def _decode(value):
    if isinstance(value, dict):
        return value
    if value in (None, ''):
        return {}
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _exception_key(year, month, version):
    return f'schedule_exceptions_v1_{year}_{month}_{version}'


def _accepted_exception_ids(value):
    """Validate the public payload; malformed acknowledgements are never ignored."""
    if not isinstance(value, list) or any(
        not isinstance(item, str) or re.fullmatch(r'[0-9a-f]{64}', item) is None
        for item in value
    ):
        raise ValueError('accepted_exceptions must be a list of valid warning IDs.')
    return sorted(set(value))


def _read_accepted_exceptions(db, year, month, version, *, version_id=None):
    """Read acknowledgements belonging to this exact saved-version row.

    Version numbers can be reused after deletion by this or the original app.
    Binding to the row's primary key prevents an orphaned configuration value
    from acknowledging warnings on an unrelated replacement version.
    """
    if version is None:
        return []
    if version_id is None:
        row = db.execute(text(
            'SELECT id FROM saved_schedule_versions WHERE year=:y AND month=:m AND version=:v'),
            {'y': year, 'm': month, 'v': version}).mappings().fetchone()
        if not row:
            return []
        version_id = row['id']
    value = db.execute(text('SELECT value FROM global_config WHERE key=:key'),
                       {'key': _exception_key(year, month, version)}).scalar_one_or_none()
    stored = _decode(value)
    stored_id = stored.get('version_id')
    if isinstance(stored_id, bool) or not isinstance(stored_id, int) or stored_id != int(version_id):
        return []
    try:
        return _accepted_exception_ids(stored.get('accepted_exceptions'))
    except ValueError:
        # A corrupt/obsolete stored value must not make read-only loading fail.
        return []


def _write_accepted_exceptions(db, year, month, version, version_id, accepted):
    """Use the caller's version-write transaction; never commit independently."""
    value = json.dumps({'version_id': int(version_id), 'accepted_exceptions': accepted})
    db.execute(text(
        'INSERT INTO global_config (key,value) VALUES (:key,:value) '
        'ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value'),
        {'key': _exception_key(year, month, version), 'value': value})


def _decorate_report(report, accepted_exceptions=()):
    """Acknowledgements label warnings; they never remove validation evidence."""
    report = dict(report)
    issues = [dict(issue) for issue in report.get('issues', [])]
    current_ids = {issue['id'] for issue in issues if isinstance(issue.get('id'), str)}
    accepted = set(accepted_exceptions) & current_ids
    accepted_count = 0
    for issue in issues:
        issue['accepted'] = issue.get('id') in accepted
        accepted_count += int(issue['accepted'])
    report['issues'] = issues
    report['accepted_exceptions'] = sorted(accepted)
    report['summary'] = dict(report.get('summary', {}),
                             active_warnings=len(issues) - accepted_count,
                             accepted_warnings=accepted_count)
    return report


def _availability_status(days, surgeons, availability, team_day_prefs):
    """Describe requests for these dates, without implying overall eligibility.

    Keep this independent of assignments, rest and caps: a manual override must
    remain selectable, and the shared schedule validator reports those conflicts.
    The preceding-day derivation uses complete source requests before restricting
    the response dates, so leave on next month's first day is still represented.
    """
    dates = sorted({rules.as_date(day).isoformat() for day in days
                    if rules.as_date(day) is not None})
    requested_dates = set(dates)
    requests = {}
    for sid, rows in rules.derive_no_call_requests(availability).items():
        for row in rows:
            if row['date'] in requested_dates:
                requests.setdefault((row['date'], sid), []).append(row)

    result = {}
    for day in dates:
        current = rules.as_date(day)
        result[day] = {}
        for surgeon in surgeons:
            sid = int(surgeon['id'])
            reasons, qualifiers = [], []
            unavailable = study_leave = no_call = False
            for row in requests.get((day, sid), []):
                kind = row.get('request_type')
                if kind == 'unavailable':
                    unavailable = True
                    reasons.append(f'Unavailable request for {day}.')
                elif kind == 'study_leave':
                    study_leave = True
                    reasons.append(f'Study leave on {day}.')
                elif kind == 'no_call':
                    no_call = True
                    if not row.get('automatic'):
                        reasons.append(f'No-call request for {day}.')
                    sources = row.get('sources') if row.get('automatic') else row.get('derived_sources')
                    if row.get('automatic') and not sources:
                        sources = [{'date': row.get('source_date'),
                                    'request_type': row.get('source_type')}]
                    if sources:
                        qualifiers.append('automatic')
                        for source in sources:
                            source_day = rules.as_date(source.get('date'))
                            if source_day is not None:
                                source_kind = 'study leave' if source.get('request_type') == 'study_leave' else 'unavailability'
                                reasons.append(f'Automatic no call before {source_kind} on {source_day.isoformat()}.')
            team = surgeon.get('team')
            preferences = (team_day_prefs or {}).get(team, {}) or {}
            raw_preference = preferences.get(current.weekday(), preferences.get(str(current.weekday()), 0))
            try:
                team_no_call = int(raw_preference) == 2
            except (TypeError, ValueError):
                team_no_call = False
            if team_no_call:
                no_call = True
                qualifiers.append('team')
                reasons.append(f'{team} has a no-call preference on {current.strftime("%A")}.')

            if unavailable or study_leave:
                status = 'unavailable'
                label = 'Unavailable (study leave)' if study_leave else 'Unavailable'
            elif no_call:
                status = 'no_call'
                suffix = ', '.join(dict.fromkeys(qualifiers))
                label = f'No call ({suffix})' if suffix else 'No call'
            else:
                status, label = 'available', 'Available'
            result[day][str(sid)] = {
                'status': status, 'label': label,
                'reasons': list(dict.fromkeys(reasons)),
            }
    return result


def _context(year, month, *, schedule=None, prior_overrides=None, confirmed_empty=False, version_id=None):
    surgeons = h.get_all_surgeons()
    h.apply_monthly_nlth(surgeons, year, month)
    config = h.get_global_config()
    max_calls = h.get_max_calls_config()
    availability = h.get_availability_requests()
    team_prefs = h.get_team_day_prefs()
    holidays_set = {day.isoformat() for day in holidays.HK(years=[year - 1, year, year + 1])}
    prior = h.resolve_prior_context(year, month, surgeons, overrides=prior_overrides,
                                   confirmed_empty=confirmed_empty)
    if prior.get('errors'):
        raise ValueError(' '.join(str(error) for error in prior['errors']))
    versions = _versions(year, month)
    row = h.get_db().execute(text(
        'SELECT preassignment_data FROM preassignments WHERE year=:y AND month=:m'),
        {'y': year, 'm': month}).mappings().fetchone()
    preassignments = _schedule_ids(_decode(row['preassignment_data']) if row else {},
                                  surgeons, year, month, fixed=True)
    selected_version = None
    if schedule is None:
        if version_id is not None:
            chosen = next((v for v in versions if v['version_id'] == int(version_id)), None)
            if not chosen:
                raise ValueError('This saved version is no longer available. Open the month to see other versions.')
        else:
            chosen = next((version for version in versions if version['published']),
                          versions[0] if versions else None)
        if chosen:
            selected_version = chosen['version']
            row = h.get_db().execute(text(
                'SELECT schedule_data FROM saved_schedule_versions '
                'WHERE id=:id'),
                {'id': chosen['version_id']}).mappings().fetchone()
            if not row:
                raise ValueError('This saved version is no longer available.')
            schedule = _decode(row['schedule_data']) if row else {}
        else:
            row = h.get_db().execute(text(
                'SELECT schedule_data FROM saved_schedule WHERE year=:y AND month=:m'),
                {'y': year, 'm': month}).mappings().fetchone()
            schedule = _decode(row['schedule_data']) if row else {}
    schedule = _schedule_ids(schedule, surgeons, year, month)
    ctx = dict(year=year, month=month, days=_days(year, month), levels=LEVELS,
               surgeons=surgeons, config=config, max_calls=max_calls,
               availability=availability, team_day_prefs=team_prefs,
               holidays=holidays_set, prior=prior, versions=versions,
               schedule=schedule, selected_version=selected_version,
               preassignments=preassignments, soft_rules=rules.resolve_soft_rules(config))
    status_dates = ctx['days'] + list(prior.get('dates', {}).values())
    ctx['availability_status'] = _availability_status(status_dates, surgeons, availability, team_prefs)
    accepted = _read_accepted_exceptions(h.get_db(), year, month, selected_version)
    ctx['report'] = _report(ctx, schedule, accepted_exceptions=accepted)
    ctx['accepted_exceptions'] = ctx['report']['accepted_exceptions']
    return ctx


def _report(ctx, schedule, *, fixed=None, accepted_exceptions=()):
    report = rules.validate_schedule(
        schedule, ctx['surgeons'], days=ctx['days'], availability=ctx['availability'],
        config=ctx['config'], max_calls_config=ctx['max_calls'],
        public_holidays=ctx['holidays'],
        prev_schedule=ctx['prior'].get('previous_weekend_schedule') or ctx['prior'].get('schedule'),
        preassignments=ctx['preassignments'] if fixed is None else fixed,
        team_day_prefs=ctx['team_day_prefs'])
    report['history'] = {'needs_confirmation': ctx['prior'].get('needs_confirmation', False),
                         'warnings': ctx['prior'].get('warnings', [])}
    return _decorate_report(report, accepted_exceptions)


def _report_for_edits(ctx, data):
    fixed = {day: dict(row) for day, row in ctx['preassignments'].items()}
    if 'preassignments' in data:
        fixed = _schedule_ids(data['preassignments'] or {}, ctx['surgeons'],
                              ctx['year'], ctx['month'], fixed=True)
    if data.get('manual_assignments'):
        manual = _schedule_ids(data['manual_assignments'], ctx['surgeons'],
                               ctx['year'], ctx['month'], fixed=True)
        for day, row in manual.items():
            fixed.setdefault(day, {}).update(row)
    accepted = (_accepted_exception_ids(data['accepted_exceptions'])
                if 'accepted_exceptions' in data else ctx.get('accepted_exceptions', []))
    return _report(ctx, ctx['schedule'], fixed=fixed, accepted_exceptions=accepted)


def _public_context(ctx):
    result = {key: value for key, value in ctx.items()
              if key not in ('availability', 'holidays')}
    result['surgeons'] = [dict(s, eligible_levels=rules.eligible_levels(s)) for s in ctx['surgeons']]
    result['config'] = {key: value for key, value in ctx['config'].items()
                        if not key.startswith('schedule_exceptions_v1_')}
    result['holidays'] = sorted(day for day in ctx['holidays'] if day in ctx['days'])
    result['local_test'] = current_app.config.get('LOCAL_TEST_MODE', False)
    selected = next((row for row in ctx['versions'] if row['version'] == ctx['selected_version']), None)
    result['version'] = ctx['selected_version']
    result['published'] = bool(selected and selected['published'])
    result['version_name'] = selected['name'] if selected else ''
    result['database_notice'] = 'Local test copy — saves use the connected Supabase database.'
    return result


class MissingHistory(ValueError):
    def __init__(self, prior):
        self.prior = prior
        super().__init__('Enter the previous month’s last two days or explicitly confirm no calls.')


def generation_request(data):
    year, month = _month(data)
    ctx = _context(year, month, schedule={}, prior_overrides=data.get('prior_last_two'),
                   confirmed_empty=data.get('confirmed_empty') is True)
    if ctx['prior'].get('needs_confirmation'):
        raise MissingHistory(ctx['prior'])
    fixed = ctx['preassignments']
    if 'preassignments' in data:
        fixed = _schedule_ids(data['preassignments'] or {}, ctx['surgeons'], year, month, fixed=True)
    return ctx, fixed


def solver_inputs(ctx, fixed):
    return dict(days=ctx['days'], surgeons=ctx['surgeons'],
                prev_schedule=ctx['prior'].get('previous_weekend_schedule') or ctx['prior'].get('schedule'),
                public_holidays=sorted(ctx['holidays']), preassignments=fixed, allow_empty=True,
                config_override={k: v for k, v in ctx['config'].items() if not k.startswith('schedule_exceptions_v1_')},
                max_calls_override=ctx['max_calls'], availability_override=ctx['availability'],
                team_day_prefs_override=ctx['team_day_prefs'])


def register_scheduling_workspace(app, admin_required, solve_jobs):
    app.config['LOCAL_TEST_MODE'] = __import__('os').environ.get('PMH_LOCAL_TEST') == '1'

    def default_month():
        today = dt.datetime.now(ZoneInfo('Asia/Hong_Kong')).date()
        next_month = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
        return next_month.year, next_month.month

    @app.route('/schedule_workspace')
    @admin_required
    def schedule_workspace():
        try:
            year, month = _month(request.args) if request.args.get('year') else default_month()
        except ValueError as error:
            return str(error), 400
        return render_template('schedule_workspace.html', year=year, month=month)

    @app.route('/new_schedule')
    @admin_required
    def new_schedule():
        return redirect(url_for('schedule_workspace', **request.args.to_dict()))

    @app.route('/edit_publish')
    @admin_required
    def edit_publish():
        return redirect(url_for('schedule_workspace', **request.args.to_dict()))

    @app.route('/api/scheduling/context')
    @admin_required
    def scheduling_context():
        try:
            return jsonify(_public_context(_context(*_month(request.args), version_id=request.args.get('version_id'))))
        except ValueError as error:
            return jsonify(error=str(error)), 400

    @app.get('/api/scheduling/import-template')
    @admin_required
    def scheduling_import_template():
        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter

        try:
            year, month = _month(request.args)
        except ValueError as error:
            return jsonify(error=str(error)), 400
        book = Workbook()
        sheet = book.active
        sheet.title = 'Call Schedule'
        sheet.append(['Date', *LEVELS])
        sheet.freeze_panes = 'B2'
        for column in range(1, len(LEVELS) + 2):
            sheet.column_dimensions[get_column_letter(column)].width = 18
        for day in _days(year, month):
            sheet.append([dt.date.fromisoformat(day)])
        output = BytesIO()
        book.save(output)
        output.seek(0)
        return send_file(output, as_attachment=True, download_name=f'call-list-{year}-{month:02d}.xlsx')

    @app.post('/api/scheduling/import')
    @admin_required
    def scheduling_import():
        try:
            year, month = _month(request.form)
            surgeons = h.get_all_surgeons()
            matches = json.loads(request.form.get('name_matches', '{}'))
            if not isinstance(matches, dict):
                raise ValueError('Invalid surgeon matches.')
            rows, count, missing = read_call_list(request.files.get('file'), year, month, surgeons,
                                                shift=request.form.get('shift'), name_matches=matches)
            schedule = _schedule_ids(rows, surgeons, year, month)
        except ImportChoices as error:
            return jsonify(message=str(error), **error.choices)
        except ValueError as error:
            return jsonify(error=str(error)), 400
        return jsonify(schedule=schedule, assignments=count, dates=len(rows), missing_levels=missing)

    @app.route('/api/scheduling/validate', methods=['POST'])
    @admin_required
    def scheduling_validate():
        data = request.get_json(silent=True) or {}
        try:
            year, month = _month(data)
            ctx = _context(year, month, schedule=data.get('schedule', {}),
                           prior_overrides=data.get('prior_last_two'),
                           confirmed_empty=data.get('confirmed_empty') is True)
            ctx['report'] = _report_for_edits(ctx, data)
            return jsonify(ctx['report'])
        except ValueError as error:
            return jsonify(error=str(error)), 400

    @app.route('/list_schedule_versions')
    @admin_required
    def list_schedule_versions():
        try:
            return jsonify(versions=_versions(*_month(request.args)))
        except ValueError as error:
            return jsonify(error=str(error)), 400

    @app.route('/load_schedule_version')
    @admin_required
    def load_schedule_version():
        try:
            year, month = _month(request.args)
            version = int(request.args.get('version'))
            row = h.get_db().execute(text(
                'SELECT id, schedule_data, published, version_name FROM saved_schedule_versions '
                'WHERE year=:y AND month=:m AND version=:v'),
                {'y': year, 'm': month, 'v': version}).mappings().fetchone()
            if not row:
                return jsonify(error='Version not found.'), 404
            ctx = _context(year, month, schedule=_decode(row['schedule_data']))
            accepted = _read_accepted_exceptions(h.get_db(), year, month, version, version_id=row['id'])
            ctx['report'] = _decorate_report(ctx['report'], accepted)
            return jsonify(schedule=ctx['schedule'], report=ctx['report'], version=version,
                           accepted_exceptions=ctx['report']['accepted_exceptions'],
                           name=row.get('version_name') or f'v{version}', published=bool(row['published']))
        except (TypeError, ValueError) as error:
            return jsonify(error=str(error)), 400

    def save_version(data, *, legacy=False):
        try:
            year, month = _month(data)
            requested_acceptances = (_accepted_exception_ids(data['accepted_exceptions'])
                                     if 'accepted_exceptions' in data else None)
            ctx = _context(year, month, schedule=data.get('schedule', {}),
                           prior_overrides=data.get('prior_last_two'),
                           confirmed_empty=data.get('confirmed_empty') is True)
            schedule = _names(ctx['schedule'], ctx['surgeons'])
            ctx['report'] = _report_for_edits(ctx, data)
            publish = data.get('publish') is True
            overwrite = data.get('overwrite_version')
            overwrite = int(overwrite) if overwrite not in (None, '') else None
            name = str(data.get('version_name') or '').strip()[:120]
        except (TypeError, ValueError) as error:
            return jsonify(error=str(error)), 400
        db = h.get_db()
        db.commit()  # End the context's read transaction before the explicit write.
        with db.begin():
            if overwrite is not None:
                lock = ' FOR UPDATE' if db.dialect.name == 'postgresql' else ''
                row = db.execute(text(
                    'SELECT id, version_name, published FROM saved_schedule_versions '
                    'WHERE year=:y AND month=:m AND version=:v' + lock),
                    {'y': year, 'm': month, 'v': overwrite}).mappings().fetchone()
                if not row:
                    return jsonify(error='Overwrite target version not found.'), 404
                if row['published'] and not publish:
                    return jsonify(error='The published call list is protected. Save a new draft instead.'), 409
                if 'overwrite_id' in data and data['overwrite_id'] != row['id']:
                    return jsonify(error='This version was replaced. Reopen the month to review it.'), 409
                version = overwrite
                version_id = row['id']
                if requested_acceptances is None:
                    requested_acceptances = _read_accepted_exceptions(
                        db, year, month, version, version_id=version_id)
                name = name or row.get('version_name') or f'v{version}'
                db.execute(text(
                    f'UPDATE saved_schedule_versions SET version_name=:name, '
                    f'schedule_data={h.json_cast("data")}, published=:published, updated_at={h.sql_now()} '
                    'WHERE year=:y AND month=:m AND version=:v'),
                    {'name': name, 'data': json.dumps(schedule), 'published': publish,
                     'y': year, 'm': month, 'v': version})
            else:
                version, version_id, name = insert_version(db, year, month, schedule, name, publish)
            ctx['report'] = _decorate_report(ctx['report'], requested_acceptances or [])
            _write_accepted_exceptions(db, year, month, version, version_id,
                                       ctx['report']['accepted_exceptions'])
            if publish:
                db.execute(text(
                    f'UPDATE saved_schedule_versions SET published={h.sql_false()} '
                    'WHERE year=:y AND month=:m AND version<>:v'),
                    {'y': year, 'm': month, 'v': version})
            if legacy:
                db.execute(text(
                    f'INSERT INTO saved_schedule (year, month, schedule_data) VALUES (:y,:m,{h.json_cast("data")}) '
                    'ON CONFLICT (year, month) DO UPDATE SET schedule_data=EXCLUDED.schedule_data'),
                    {'y': year, 'm': month, 'data': json.dumps(schedule)})
        return jsonify(version=version, version_id=version_id, version_name=name, published=publish,
                       overwrote=overwrite is not None, report=ctx['report'],
                       accepted_exceptions=ctx['report']['accepted_exceptions'])

    @app.route('/save_schedule_version', methods=['POST'])
    @admin_required
    def save_schedule_version():
        return save_version(request.get_json(silent=True) or {})

    @app.route('/save_schedule', methods=['POST'])
    @admin_required
    def save_schedule():
        data = request.form.to_dict()
        data.setdefault('year', request.args.get('year'))
        data.setdefault('month', request.args.get('month'))
        try:
            data['schedule'] = json.loads(data.get('schedule_json') or '{}')
        except ValueError:
            return jsonify(error='Invalid schedule data.'), 400
        result = save_version(data, legacy=True)
        if isinstance(result, tuple):
            return result
        flash('Draft saved. Review its balance and warnings in the workspace.', 'success')
        return redirect(url_for('schedule_workspace', year=data.get('year'), month=data.get('month')))

    @app.route('/save_schedule_version_form', methods=['POST'])
    @admin_required
    def save_schedule_version_form():
        data = request.form.to_dict()
        try:
            data['schedule'] = json.loads(data.get('schedule_json_ids') or '{}')
        except ValueError:
            return jsonify(error='Invalid schedule data.'), 400
        data['publish'] = data.get('publish') in ('1', 'true', 'True', 'on')
        result = save_version(data)
        if isinstance(result, tuple):
            return result
        flash('Schedule version saved. Scheduling exceptions are shown in the workspace.', 'success')
        return redirect(url_for('schedule_workspace', year=data.get('year'), month=data.get('month')))

    @app.route('/publish_schedule_version', methods=['POST'])
    @admin_required
    def publish_schedule_version():
        data = request.get_json(silent=True) or {}
        try:
            year, month = _month(data)
            version = int(data.get('version'))
            row = h.get_db().execute(text(
                'SELECT schedule_data FROM saved_schedule_versions WHERE year=:y AND month=:m AND version=:v'),
                {'y': year, 'm': month, 'v': version}).mappings().fetchone()
            if not row:
                return jsonify(error='Version not found.'), 404
            return save_version(dict(data, schedule=_decode(row['schedule_data']),
                                     overwrite_version=version, publish=data.get('published', True) is True))
        except (TypeError, ValueError) as error:
            return jsonify(error=str(error)), 400

    @app.route('/save_prior_last_two', methods=['POST'])
    @admin_required
    def save_prior_last_two():
        data = request.get_json(silent=True) or {}
        try:
            year, month = _month(data)
            surgeons = h.get_all_surgeons()
            corrections = {}
            for key in ('m2', 'm1'):
                entries = _coerce_assignments(data.get(key) or {}, surgeons)
                if data.get('confirmed_empty') is True and not any(entries.values()):
                    entries['__confirmed_empty__'] = True
                corrections[key] = entries
            h.get_db().commit()
            h.save_prior_last_two(year, month, corrections['m2'], corrections['m1'])
            return jsonify(ok=True, prior=h.resolve_prior_context(year, month, surgeons))
        except (TypeError, ValueError) as error:
            return jsonify(error=str(error)), 400

    def job_result(job):
        return {key: value for key, value in job.items() if key != 'cancel_event'}

    def run_job(job, ctx, preassignments, limit, updates=None, deadline=None):
        with app.app_context():
            try:
                from scheduler import solve_schedule_or_tools
                def progress(info):
                    job['progress'] = info
                    if updates is not None:
                        updates.put(dict(status='running', progress=info))
                solution, objective = solve_schedule_or_tools(
                    **solver_inputs(ctx, preassignments),
                    time_limit_seconds=limit, request_deadline=deadline,
                    num_search_workers=app.config.get('SOLVE_SEARCH_WORKERS', 8),
                    cancel_event=job['cancel_event'], progress_callback=progress)
                if job['cancel_event'].is_set():
                    job['status'] = 'cancelled'
                    return
                if not isinstance(solution, dict) or 'errors' in solution:
                    job.update(status='failed', errors=(solution or {}).get('errors', ['No result was found.']),
                               analysis=(solution or {}).get('analysis'), report=(solution or {}).get('__report__'))
                    return
                clean = _schedule_ids(solution, ctx['surgeons'], ctx['year'], ctx['month'])
                report = solution.get('__report__') or _report(ctx, clean, fixed=preassignments)
                report['history'] = ctx['report']['history']
                report = _decorate_report(report, [])
                job.update(status='done', solution=clean, best=objective, report=report, accepted_exceptions=[],
                           solver_mode=solution.get('__solver_mode__', 'monthly_priority'),
                           fallback_used=False, attempt_mode='maximum_coverage')
            except Exception as error:
                app.logger.error('Scheduling job failed (%s)', type(error).__name__)
                job.update(status='failed', errors=['The solver could not complete. Please try again.'])
            finally:
                if updates is not None:
                    updates.put(job_result(job))

    def stream_job(job, ctx, fixed, limit, deadline):
        # Cloud Run may send a follow-up poll to another instance. Keep this
        # request active for the entire solve and release its DB connection
        # through normal Flask teardown before iterating the response.
        updates = SimpleQueue()
        worker = threading.Thread(target=run_job, args=(job, ctx, fixed, limit, updates, deadline), daemon=True)
        try:
            yield app.json.dumps(dict(status='running', progress=job['progress'])) + '\n'
            worker.start()
            while True:
                try:
                    update = updates.get(timeout=2)
                except Empty:
                    # Keep the connection active and detect disconnected clients
                    # even while CP-SAT is in a long search stage.
                    yield '\n'
                    continue
                yield app.json.dumps(update) + '\n'
                if update['status'] != 'running':
                    return
        finally:
            if job['status'] == 'running':
                job['cancel_event'].set()

    @app.route('/start_solve', methods=['POST'])
    @admin_required
    def start_solve():
        started = time.monotonic()
        data = request.get_json(silent=True) or {}
        try:
            ctx, fixed = generation_request(data)
            limit = max(5, min(600, int(data.get('time_limit_seconds', 60))))
        except MissingHistory as error:
            return jsonify(error=str(error), prior=error.prior), 409
        except (TypeError, ValueError) as error:
            return jsonify(error=str(error)), 400
        job = dict(status='running', best=None, accepted_exceptions=[], progress={'stage': 'Preparing model'},
                   public_holidays=sorted(ctx['holidays']), cancel_event=threading.Event())
        if request.accept_mimetypes.best_match(['application/json', 'application/x-ndjson']) == 'application/x-ndjson':
            budget = app.config.get('SOLVE_REQUEST_BUDGET_SECONDS')
            deadline = started + budget if budget else None
            return Response(stream_job(job, ctx, fixed, limit, deadline), mimetype='application/x-ndjson',
                            headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no', 'Vary': 'Accept'})

        # Older clients still expect a job ID and the status/cancel endpoints.
        job_id = uuid.uuid4().hex
        solve_jobs[job_id] = job
        threading.Thread(target=run_job, args=(job, ctx, fixed, limit), daemon=True).start()
        return jsonify(job_id=job_id)

    @app.route('/solve_status/<job_id>')
    @admin_required
    def solve_status(job_id):
        job = solve_jobs.get(job_id)
        if not job:
            return jsonify(status='unknown', error='This job is no longer available. Reload the workspace and generate again.'), 404
        return jsonify(job_result(job))

    @app.route('/cancel_solve/<job_id>', methods=['POST'])
    @admin_required
    def cancel_solve(job_id):
        job = solve_jobs.get(job_id)
        if not job:
            return jsonify(status='not_found'), 404
        if job['status'] == 'running':
            job['cancel_event'].set()
            job['status'] = 'cancelled'
        return jsonify(status=job['status'])

    @app.route('/scheduling_priorities', methods=['GET', 'POST'])
    @admin_required
    def scheduling_priorities():
        if request.method == 'GET':
            config = h.get_global_config()
            default_config = rules.get_effective_config({})
            return render_template('scheduling_priorities.html', config=config,
                                   soft_rules=rules.resolve_soft_rules(config),
                                   default_rules=rules.resolve_soft_rules(default_config),
                                   default_soft_rules=rules.resolve_soft_rules(default_config),
                                   max_calls=h.get_max_calls_config(), prefs=h.get_team_day_prefs(),
                                   teams=['Team 1', 'Team 2', 'Team 3', 'Team 4', 'Urology'])
        data = request.get_json(silent=True)
        if data is None:
            data = request.form.to_dict()
            try:
                data['rules'] = json.loads(data.get('scheduling_soft_rules', '[]'))
                data['settings'] = json.loads(data.get('settings', '{}'))
            except (ValueError, TypeError):
                return jsonify(error='Invalid scheduling settings.'), 400
        try:
            catalog = {row['id']: row for row in rules.resolve_soft_rules({})}
            saved = []
            for entry in data.get('rules', []):
                if entry.get('id') not in catalog:
                    raise ValueError('Unknown soft constraint.')
                priority, weight = int(entry.get('priority', 3)), int(entry.get('weight', 50))
                if not 1 <= priority <= 20 or not 1 <= weight <= 10000:
                    raise ValueError('Priorities must be 1–20 and weights 1–10000; use the switch to disable a rule.')
                saved.append({'id': entry['id'], 'enabled': entry.get('enabled', True) is True,
                              'priority': priority, 'weight': weight})
            if len(saved) != len(catalog) or len({row['id'] for row in saved}) != len(catalog):
                raise ValueError('Include each soft constraint exactly once.')
            settings = data.get('settings') or {}
            bounds = {'spacing_threshold': (3, 31), 'unavail_credit_days': (1, 31),
                      'max_weekend_calls': (0, 31), 'min_calls_nlth': (0, 31),
                      'fairness_hard_cap_range': (0, 1), 'unavail_deadline_day': (1, 31)}
            updated = {'scheduling_soft_rules': json.dumps(saved)}
            for key, (low, high) in bounds.items():
                if key in settings:
                    value = int(settings[key])
                    if not low <= value <= high:
                        raise ValueError(f'{key} must be between {low} and {high}.')
                    updated[key] = str(value)
            for key in ('no_call_hard', 'enable_unavail_deadline'):
                if key in settings:
                    updated[key] = '1' if str(settings[key]).lower() in ('1', 'true') else '0'
            if 'unavail_deadline_time' in settings:
                value = str(settings['unavail_deadline_time'])
                dt.datetime.strptime(value, '%H:%M')
                updated['unavail_deadline_time'] = value
            team_prefs = data.get('team_day_prefs')
            if team_prefs is not None:
                team_prefs = {str(team): {int(day): int(value) for day, value in entries.items()}
                              for team, entries in team_prefs.items()}
                if any(day not in range(7) or value not in (-1, 0, 1, 2)
                       for entries in team_prefs.values() for day, value in entries.items()):
                    raise ValueError('Invalid team weekday preference.')
            h.update_global_config(updated)
            if team_prefs is not None:
                h.update_team_day_prefs(team_prefs)
            return jsonify(ok=True, soft_rules=rules.resolve_soft_rules(h.get_global_config()))
        except (ValueError, TypeError, AttributeError) as error:
            return jsonify(error=str(error)), 400

    @app.route('/global_config', methods=['GET', 'POST'])
    @admin_required
    def global_config_page():
        return redirect(url_for('scheduling_priorities'), code=303)

    @app.route('/constraint_weights', methods=['GET', 'POST'])
    @admin_required
    def constraint_weights():
        return redirect(url_for('scheduling_priorities'), code=303)
