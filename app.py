import random
import math
import datetime
from functools import wraps
import calendar
import json
import holidays
import threading, uuid
from dateutil.parser import parse
import os
import io
from sqlalchemy import text
from dotenv import load_dotenv
from helper import *
from helper import save_prior_last_two as save_prior_last_two_db
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, g, session, send_file, abort
from flask_wtf import CSRFProtect
from flask_wtf.csrf import generate_csrf
from jinja2 import TemplateNotFound
from itsdangerous import BadData, URLSafeTimedSerializer
import team_duty


def sanitize_call_levels(call_levels_list):
    """
    Validate and sanitize a list of call-level strings.
    - Strips empty / whitespace-only entries.
    - Enforces the Urology rule: a surgeon may have 'Urology' only with
      '1A' and/or '1B' (or alone). Any level outside {'1A','1B','Urology'}
      alongside 'Urology' is dropped.
    Returns a deduplicated list preserving canonical order.
    """
    canonical_order = ['1A', '1B', 'Urology', '2A', '2B', '3', '4']
    cleaned = []
    seen = set()
    for raw in (call_levels_list or []):
        token = str(raw or '').strip()
        if not token or token in seen:
            continue
        cleaned.append(token)
        seen.add(token)

    if 'Urology' in seen:
        allowed_with_urology = {'Urology', '1A', '1B'}
        cleaned = [lvl for lvl in cleaned if lvl in allowed_with_urology]

    cleaned.sort(key=lambda lvl: canonical_order.index(lvl) if lvl in canonical_order else 999)
    return cleaned


def coerce_json_column(value):
    """
    Read JSON from a DB column that may be NULL or already decoded as dict
    (e.g. Postgres JSON/JSONB). Never call json.loads on None.
    """
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
    return None


def create_app(*, initialize_db=False):
    if os.environ.get("K_SERVICE"):
        required_settings = (
            "DATABASE_URL", "SECRET_KEY", "BASIC_AUTH_USERNAME", "BASIC_AUTH_PASSWORD",
        )
        missing_settings = [name for name in required_settings if not os.environ.get(name)]
        if missing_settings:
            raise RuntimeError("Missing Cloud Run runtime settings: " + ", ".join(missing_settings))

    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY","dev-key")
    # Cookie and request safety
    is_dev = os.environ.get("FLASK_ENV", "development") == "development"
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = not is_dev
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_CONTENT_LENGTH_BYTES", 2 * 1024 * 1024))
    # CSRF
    csrf = CSRFProtect(app)

    @app.get("/healthz")
    def healthz():
        return "", 204, {"Cache-Control": "no-store"}

    load_dotenv()
    app.config['BASIC_AUTH_USERNAME'] = os.getenv('BASIC_AUTH_USERNAME')
    app.config['BASIC_AUTH_PASSWORD'] = os.getenv('BASIC_AUTH_PASSWORD')

    def is_valid_admin_credentials(username, password):
        expected_user = app.config.get('BASIC_AUTH_USERNAME')
        expected_pass = app.config.get('BASIC_AUTH_PASSWORD')
        return bool(
            username
            and password
            and expected_user
            and expected_pass
            and username == expected_user
            and password == expected_pass
        )

    if initialize_db:
        with app.app_context():
            init_db()

    solve_jobs = {}

    def convert_schedule_ids_to_names(schedule, id_to_name):
        """
        Convert a day/level schedule keyed by surgeon IDs (or names) into a
        name-based schedule using the provided lookup.
        """
        sched_by_name = {}
        for day, assigns in (schedule or {}).items():
            if not isinstance(assigns, dict):
                continue
            sched_by_name.setdefault(day, {})
            for lvl, val in assigns.items():
                if val in [None, ""]:
                    sched_by_name[day][lvl] = None
                    continue
                try:
                    sid = int(val)
                    sched_by_name[day][lvl] = id_to_name.get(sid)
                except Exception:
                    sched_by_name[day][lvl] = val
        return sched_by_name

    def normalize_schedule_for_template(sched):
        """
        Ensure schedule is a day -> {level: name} dict for new_schedule template/JS.
        Handles null/malformed per-day payloads and accidental error payloads in DB.
        """
        if sched is None:
            return None
        if not isinstance(sched, dict):
            return None
        # Solver/validation error objects saved or returned as dict
        if "errors" in sched and set(sched.keys()) <= {"errors", "analysis"}:
            return None
        out = {}
        for day, assigns in sched.items():
            try:
                datetime.date.fromisoformat(str(day))
            except Exception:
                continue
            if isinstance(assigns, dict):
                out[day] = assigns
            elif assigns is None:
                out[day] = {}
            else:
                out[day] = {}
        return out

    def extract_solver_mode(schedule_obj):
        if not isinstance(schedule_obj, dict):
            return None
        mode = schedule_obj.get("__solver_mode__")
        if mode in [None, ""]:
            return None
        return str(mode)

    @app.context_processor
    def utility_processor():
        return {
            'parse_call_levels': parse_call_levels,
            'csrf_token': lambda: generate_csrf(),
            'is_admin_logged_in': lambda: bool(session.get('is_admin_logged_in')),
            'local_test_mode': os.environ.get('PMH_LOCAL_TEST') == '1',
        }

    def is_admin_authenticated():
        return bool(session.get('is_admin_logged_in'))

    def admin_required(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not is_admin_authenticated():
                next_url = request.full_path if request.query_string else request.path
                return redirect(url_for('admin_login', next=next_url))
            return f(*args, **kwargs)
        return wrapped
    
    @app.after_request
    def set_security_headers(resp):
        # Core hardening headers
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        # Relaxed but safer CSP to avoid breaking CDN and inline usage
        csp = (
            "default-src 'self'; "
            "base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
            "img-src 'self' data:; style-src 'self' 'unsafe-inline' https:; "
            "script-src 'self' 'unsafe-inline' https:;"
        )
        resp.headers.setdefault("Content-Security-Policy", csp)
        # HSTS only when HTTPS or explicitly enabled
        if request.is_secure or os.environ.get("ENABLE_HSTS") == "1":
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp
    
    @app.teardown_appcontext
    def teardown_db(exception):
        close_db(exception)

    @app.route('/admin_login', methods=['GET', 'POST'])
    def admin_login():
        if request.method == 'POST':
            username = (request.form.get('username') or '').strip()
            password = request.form.get('password') or ''
            next_url = request.form.get('next') or request.args.get('next') or url_for('index')
            if is_valid_admin_credentials(username, password):
                session['is_admin_logged_in'] = True
                flash("Admin login successful.", "success")
                return redirect(next_url)
            flash("Invalid admin username or password.", "error")
            return redirect(url_for('admin_login', next=next_url))
        if session.get('is_admin_logged_in'):
            return redirect(url_for('index'))
        next_url = request.args.get('next', url_for('index'))
        return render_template('admin_login.html', next_url=next_url)

    @app.route('/admin_logout', methods=['POST'])
    def admin_logout():
        session.pop('is_admin_logged_in', None)
        flash("You have been logged out.", "success")
        return redirect(url_for('admin_login'))
            
    #############################################
    # Surgeon Management Endpoints
    #############################################

    def build_nlth_context(surgeons):
        """Build template context for the per-month NLTH surgeon panel.

        Reads `nlth_year` and `nlth_half` from the query string (with sensible
        defaults), and returns the year options, the 6 months for the selected
        half, the candidate surgeons (1A/1B only), and any saved assignments.
        """
        today = datetime.date.today()
        try:
            nlth_year = int(request.args.get('nlth_year') or today.year)
        except Exception:
            nlth_year = today.year
        nlth_half = request.args.get('nlth_half') or ('H1' if today.month <= 6 else 'H2')
        if nlth_half not in ('H1', 'H2'):
            nlth_half = 'H1'
        month_nums = list(range(1, 7)) if nlth_half == 'H1' else list(range(7, 13))
        nlth_months = [(m, calendar.month_abbr[m]) for m in month_nums]

        candidates = [
            s for s in surgeons
            if set(parse_call_levels(s.get("call_levels", ""))).intersection({"1A", "1B"})
        ]
        candidates.sort(key=lambda s: (s.get("name") or "").lower())

        assignments = get_monthly_nlth_map(nlth_year, month_nums)

        year_options = list(range(today.year - 1, today.year + 3))
        if nlth_year not in year_options:
            year_options = sorted(set(year_options) | {nlth_year})

        return {
            "nlth_year": nlth_year,
            "nlth_half": nlth_half,
            "nlth_months": nlth_months,
            "nlth_candidates": candidates,
            "nlth_assignments": assignments,
            "nlth_year_options": year_options,
        }

    @app.route('/surgeons')
    @admin_required
    def list_surgeons():
        surgeons = get_all_surgeons()
        if request.args.get('sort'):
            level_order = {"1A": 1, "1B": 1, "Urology": 2, "2A": 3, "2B": 3, "3": 4, "4": 5}
            def get_lowest_level(s):
                levels = parse_call_levels(s.get("call_levels", ""))
                if not levels:
                    return 99
                orders = [level_order.get(l, 99) for l in levels]
                return min(orders)
            surgeons.sort(key=lambda s: (get_lowest_level(s), s["name"].lower()))
        return render_template('surgeons_list.html', surgeons=surgeons, **build_nlth_context(surgeons))
    
    @app.route('/surgeons/sort_by_team_then_level')
    @admin_required
    def list_surgeons_by_team_then_level():
        surgeons = get_all_surgeons()

        # same order you use elsewhere for levels
        level_order = {"1A":1, "1B":1, "Urology":2, "2A":3, "2B":3, "3":4, "4":5}
        def lowest_level(s):
            levels = parse_call_levels(s.get("call_levels",""))
            if not levels:
                return float('inf')
            return min(level_order.get(l, float('inf')) for l in levels)

        # sort by: team (None last), then by lowest call level, then name
        surgeons.sort(key=lambda s: (
            (s['team'] or 'zzz'),
            lowest_level(s),
            s['name'].lower()
        ))

        return render_template('surgeons_list.html', surgeons=surgeons, **build_nlth_context(surgeons))

    @app.route('/surgeons/add', methods=['GET', 'POST'])
    @admin_required
    def add_surgeon():
        if request.method == 'POST':
            name = request.form['name']
            call_levels_list = sanitize_call_levels(request.form.getlist('call_levels'))
            call_levels = ','.join(call_levels_list)
            team  = request.form['team']
            try:
                less_credit = int(request.form.get('manual_less_calls_credit', 0))
            except Exception:
                less_credit = 0
            try:
                more_credit = int(request.form.get('manual_more_calls_credit', 0))
            except Exception:
                more_credit = 0
            less_credit = max(0, less_credit)
            more_credit = max(0, more_credit)
            db = get_db()
            with db.begin():
                db.execute(
                    text(
                        """
                        INSERT INTO surgeons
                            (name, call_levels, team, manual_less_calls_credit, manual_more_calls_credit)
                        VALUES
                            (:name, :levels, :team, :less_credit, :more_credit)
                        """
                    ),
                    {
                        "name": name,
                        "levels": call_levels,
                        "team": team,
                        "less_credit": less_credit,
                        "more_credit": more_credit,
                    }
                )
            flash("Surgeon added successfully!")
            return redirect(url_for('list_surgeons'))
    # Pass a default surgeon dict with "call_levels" defined so the template doesn't error out.
        default_surgeon = {
            "name": "",
            "call_levels": "",
            "team": "",
            "id": 0,
            "manual_less_calls_credit": 0,
            "manual_more_calls_credit": 0,
        }
        return render_template('surgeon_form.html', surgeon=default_surgeon, action="Add")

    @app.route('/surgeons/add_quick', methods=['POST'])
    @admin_required
    def add_surgeon_quick():
        team = (request.form.get('team') or '').strip()
        if team == "__UNASSIGNED__":
            team = ""
        db = get_db()
        with db.begin():
            db.execute(
                text(
                    """
                    INSERT INTO surgeons (name, call_levels, nlth, team, manual_less_calls_credit, manual_more_calls_credit)
                    VALUES (:name, :levels, :nlth, :team, :less_credit, :more_credit)
                    """
                ),
                {
                    "name": "",
                    "levels": "",
                    "nlth": False,
                    "team": team,
                    "less_credit": 0,
                    "more_credit": 0,
                }
            )
        flash(f"Added a new blank surgeon to {(team or 'Unassigned')}.", "success")
        return redirect(url_for('list_surgeons'))
    @app.route('/surgeons/edit/<int:surgeon_id>', methods=['GET', 'POST'])
    @admin_required
    def edit_surgeon(surgeon_id):
        db = get_db()
        if request.method == 'POST':
            try:
                name = request.form.get('name', '').strip()
                call_levels_list = sanitize_call_levels(request.form.getlist('call_levels'))
                call_levels = ','.join(call_levels_list)
                team = request.form.get('team', '')
                try:
                    less_credit = int(request.form.get('manual_less_calls_credit', 0))
                except Exception:
                    less_credit = 0
                try:
                    more_credit = int(request.form.get('manual_more_calls_credit', 0))
                except Exception:
                    more_credit = 0
                less_credit = max(0, less_credit)
                more_credit = max(0, more_credit)
                with db.begin():
                    db.execute(
                        text(
                            """
                            UPDATE surgeons
                            SET name = :name,
                                call_levels = :levels,
                                team = :team,
                                manual_less_calls_credit = :less_credit,
                                manual_more_calls_credit = :more_credit
                            WHERE id = :id
                            """
                        ),
                        {
                            "name": name,
                            "levels": call_levels,
                            "team": team,
                            "less_credit": less_credit,
                            "more_credit": more_credit,
                            "id": surgeon_id,
                        }
                    )
                flash("Surgeon updated successfully!")
                return redirect(url_for('list_surgeons'))
            except Exception as e:
                import traceback
                traceback.print_exc()
                flash(f"Failed to update surgeon: {e}", "error")
                return redirect(url_for('edit_surgeon', surgeon_id=surgeon_id))
        # GET path
        row = db.execute(
            text("SELECT * FROM surgeons WHERE id = :id"),
            {"id": surgeon_id}
        ).mappings().fetchone()
        if not row:
            flash("Surgeon not found!")
            return redirect(url_for('list_surgeons'))
        surgeon = dict(row)
        return render_template('surgeon_form.html', surgeon=surgeon, action="Edit")

    @app.route('/surgeons/update/<int:surgeon_id>', methods=['POST'])
    @admin_required
    def update_surgeon_inline(surgeon_id):
        name = request.form['name']
        call_levels_list = sanitize_call_levels(request.form.getlist('call_levels'))
        call_levels = ','.join(call_levels_list)
        team = request.form['team']
        try:
            less_credit = int(request.form.get('manual_less_calls_credit', 0))
        except Exception:
            less_credit = 0
        try:
            more_credit = int(request.form.get('manual_more_calls_credit', 0))
        except Exception:
            more_credit = 0
        less_credit = max(0, less_credit)
        more_credit = max(0, more_credit)

        db = get_db()
        with db.begin():
            db.execute(
                    text(
                        """
                        UPDATE surgeons
                        SET name = :name,
                            call_levels = :levels,
                            team = :team,
                            manual_less_calls_credit = :less_credit,
                            manual_more_calls_credit = :more_credit
                        WHERE id = :id
                        """
                    ),
                    {
                        "name": name,
                        "levels": call_levels,
                        "team": team,
                        "less_credit": less_credit,
                        "more_credit": more_credit,
                        "id": surgeon_id,
                    }
            )
            flash("Surgeon updated successfully!")
            return redirect(url_for('list_surgeons'))

    @app.route('/update_all_surgeons', methods=['POST'])
    @admin_required
    def update_all_surgeons():
        db = get_db()
        # Prepare a single text‐Clause for performance
        stmt = text("""
            UPDATE surgeons
            SET name       = :name,
                call_levels= :levels,
                team       = :team
            WHERE id         = :id
        """)

        try:
            with db.begin():
                # Fetch within the same transaction to avoid nested begin/autobegin conflicts
                surgeons = db.execute(text("SELECT * FROM surgeons")).mappings().all()
                for surgeon in surgeons:
                    sid = surgeon['id']
                    name_field = f"name_{sid}"
                    levels_field = f"call_levels_{sid}"
                    team_field = f"team_{sid}"

                    new_name   = request.form.get(name_field, surgeon['name'])
                    new_levels = sanitize_call_levels(request.form.getlist(levels_field))
                    new_levels_str = ",".join(new_levels)
                    new_team = request.form.get(team_field) or ""

                    db.execute(
                        stmt,
                        {
                            "name":   new_name,
                            "levels": new_levels_str,
                            "team":   new_team,
                            "id":     sid
                        }
                    )
            flash("Surgeon updates applied successfully!")
        except Exception as e:
            import traceback
            traceback.print_exc()
            flash(f"Failed to update surgeons: {e}", "error")
        return redirect(url_for('list_surgeons'))

    @app.route('/update_monthly_nlth', methods=['POST'])
    @admin_required
    def update_monthly_nlth():
        try:
            year = int(request.form.get('nlth_year'))
        except Exception:
            flash("Invalid year for NLTH surgeon.", "error")
            return redirect(url_for('list_surgeons'))
        half = request.form.get('nlth_half') or 'H1'
        if half not in ('H1', 'H2'):
            half = 'H1'
        month_nums = list(range(1, 7)) if half == 'H1' else list(range(7, 13))
        try:
            for m in month_nums:
                raw = request.form.get(f"nlth_surgeon_{m}")
                set_monthly_nlth(year, m, raw)
            flash("NLTH surgeon assignments saved.", "success")
        except Exception as e:
            import traceback
            traceback.print_exc()
            flash(f"Failed to save NLTH surgeon assignments: {e}", "error")
        return redirect(url_for('list_surgeons', nlth_year=year, nlth_half=half))

    #############################################
    # Maximum Calls Configuration Endpoint
    #############################################

    @app.route('/config_max_calls', methods=['GET', 'POST'])
    @admin_required
    def config_max_calls():
        if request.method == 'POST':
            balance_group = request.form.get("l2g4_balance_group")
            if balance_group is not None and balance_group not in ("G2B", "G3"):
                flash("Choose either 2B or 3 for the 2B+3 balance group.", "error")
                return redirect(url_for('config_max_calls'))
            try:
                urology_min_val = int(request.form.get("urology_min", 2))
            except Exception:
                urology_min_val = 2
            try:
                urology_max_val = int(request.form.get("urology_max", 6))
            except Exception:
                urology_max_val = 6
            urology_min_val = max(0, urology_min_val)
            urology_max_val = max(0, urology_max_val)
            try:
                level34_max_3 = max(0, int(request.form.get("level34_max_3", 10)))
            except Exception:
                level34_max_3 = 10
            try:
                level34_max_4 = max(0, int(request.form.get("level34_max_4", 10)))
            except Exception:
                level34_max_4 = 10
            try:
                l2g4_max_2b = max(0, int(request.form.get("l2g4_max_2b", 1)))
            except Exception:
                l2g4_max_2b = 1
            try:
                l2g4_max_3 = max(0, int(request.form.get("l2g4_max_3", 10)))
            except Exception:
                l2g4_max_3 = 10
            new_config = {
                "1": max(0, int(request.form.get("group_1", 10))),
                "2": max(0, int(request.form.get("group_2", 10))),
                "3": max(0, int(request.form.get("group_3", 10))),
                "4": max(0, int(request.form.get("group_4", 10))),
                "l2g1_1a": int(request.form.get("group_l2g1_1a", 4)),
                "l2g1_1a_total": max(0, int(request.form.get("group_l2g1_1a_total", 8))),
                "l2g4_max_2b": l2g4_max_2b,
                "l2g4_max_3": l2g4_max_3,
                "level34_max_3": level34_max_3,
                "level34_max_4": level34_max_4,
                "urology_min": urology_min_val,
                "urology_max": urology_max_val,
            }
            update_max_calls_config(new_config, balance_group=balance_group)
            flash("Maximum calls configuration updated successfully!")
            return redirect(url_for('config_max_calls'))
        config = get_max_calls_config()
        for group in ('1', '2', '3', '4'):
            config.setdefault(group, 10)
        config.setdefault("l2g1_1a", config.get("l2g1_1ab", 4))
        config.setdefault("l2g1_1a_total", 8)
        config.setdefault("l2g4_max_2b", 1)
        config.setdefault("l2g4_max_3", 10)
        config.setdefault("level34_max_3", config.get("3", 10))
        config.setdefault("level34_max_4", config.get("4", 10))
        config.setdefault("urology_min", 2)
        config.setdefault("urology_max", 6)
        all_surgeons = get_all_surgeons()
        level34_ids = get_level34_subgroup_ids(all_surgeons)
        level34_surgeons = sorted(
            [s for s in all_surgeons if s.get("id") is not None and int(s["id"]) in level34_ids],
            key=lambda s: (s.get("name", "") or "").lower(),
        )
        l2g4_surgeons = sorted(
            [s for s in all_surgeons if get_level2_group(s) == 4],
            key=lambda s: (s.get("name", "") or "").lower(),
        )
        return render_template(
            'config_max_calls.html',
            config_storage_error=app.config.get('GENERATION_UNAVAILABLE'),
            notification_emails=[] if app.config.get('GENERATION_UNAVAILABLE') else generation.mail.recipients(get_db()),
            mail_ready=generation.mail_enabled(),
            background_ready=not app.config.get('GENERATION_UNAVAILABLE') and generation.queue_enabled(),
            config=config,
            balance_group=get_global_config()["l2g4_balance_group"],
            level34_surgeons=level34_surgeons,
            l2g4_surgeons=l2g4_surgeons,
        )

    #############################################
    # Global Config for No Call Request Constraint Endpoint
    #############################################


            
    #############################################
    # Constraint weights Endpoints
    #############################################



    #############################################
    # Schedule Generation and Saving Endpoints
    #############################################

    # (About page removed as part of revert)


    @app.route('/cohort_horizon', methods=['POST'])
    @admin_required
    def cohort_horizon():
        data = request.get_json(silent=True) or {}
        try:
            year = int(data.get('year'))
            month = int(data.get('month'))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid year/month"}), 400

        schedule = data.get('schedule')
        if schedule is not None and not isinstance(schedule, dict):
            schedule = {}

        surgeons = get_all_surgeons()
        apply_monthly_nlth(surgeons, year, month)
        clean_sched = normalize_schedule_for_template(schedule) if schedule else {}
        payload = build_cohort_horizon_display(
            year,
            month,
            schedule=clean_sched if clean_sched else None,
            surgeons=surgeons,
        )
        return jsonify(payload)


    @app.route('/saved_schedule', methods=['GET'])
    def saved_schedule():
        year_sel, month_sel = get_year_month()
        # Generate the days for the selected period.
        days_sel = [datetime.date(year_sel, month_sel, d).isoformat() 
                    for d in range(1, calendar.monthrange(year_sel, month_sel)[1] + 1)]
        
        row_pub = get_strict_published_schedule(year_sel, month_sel)
        if row_pub:
            sched = coerce_json_column(row_pub['schedule_data']) or {}
        else:
            # Fallback: show message and empty content (do not show unpublished)
            flash("No published schedule for the selected month.", "warning")
            sched = {}

        # Use the locally computed days_sel to determine weekend_set and public holidays.
        weekend_set = {d for d in days_sel if datetime.date.fromisoformat(d).weekday() >= 5}
        hk_h = holidays.HK(years=[year_sel])
        public_holidays = {d.isoformat() for d in hk_h if d.year == year_sel and d.month == month_sel}
        return render_template('saved_schedule.html', schedule=sched, weekend_set=weekend_set, public_holidays=public_holidays,
                            year=year_sel, month=month_sel)


    @app.route('/team-duty/<int:team>', methods=['GET', 'POST'])
    @admin_required
    def team_duty_list(team):
        if team not in range(1, 5):
            abort(404)
        if app.config.get("TEAM_DUTY_UNAVAILABLE"):
            abort(503, "Team Duty List is temporarily unavailable.")
        try:
            if request.args.get("period"):
                month = team_duty.form_date(request.args["period"] + "-01")
            else:
                month = datetime.date(*get_year_month(), 1)
            if not 1900 <= month.year <= 9998:
                raise ValueError
        except ValueError:
            abort(400, "Choose a valid roster month.")

        previous_month = (month - datetime.timedelta(days=1)).replace(day=1)
        next_month = (month + datetime.timedelta(days=32)).replace(day=1)
        revision, state = team_duty.load_roster(team)
        published = get_strict_published_schedule(month.year, month.month)
        previous = get_strict_published_schedule(previous_month.year, previous_month.month)

        def published_data(row):
            value = coerce_json_column(row["schedule_data"]) if row else None
            return value if isinstance(value, dict) else {}

        last_day = next_month - datetime.timedelta(days=1)
        requests = availability_rows(get_db(), window=(month.isoformat(), last_day.isoformat()))
        roster = team_duty.build_month(
            team, month, state, get_all_surgeons(), availability_from_rows(requests, include_derived=False),
            published_data(published), published_data(previous),
        )
        period = month.strftime("%Y-%m")
        page_url = url_for("team_duty_list", team=team, period=period)
        preview = None
        if request.method == "POST":
            action = request.form.get("action")
            serializer = URLSafeTimedSerializer(app.secret_key, salt="team-duty-comp-leave")
            try:
                if request.form.get("revision") != str(revision):
                    raise ValueError("This roster was updated in another session. Reload and try again.")
                if action in ("preview_comp", "apply_comp") and published is None:
                    raise ValueError("Publish the call list for this month before assigning compensatory leave automatically.")
                if action == "preview_comp":
                    entries, unplaced = team_duty.plan_comp_leave(roster, state["settings"])
                    fingerprint = team_duty.comp_plan_key(revision, roster, state["settings"], entries)
                    token = serializer.dumps({"team": team, "period": period, "key": fingerprint, "entries": entries})
                    preview = team_duty.comp_preview(roster, entries, unplaced, token)
                elif action == "apply_comp":
                    try:
                        plan = serializer.loads(request.form.get("token", ""), max_age=1800)
                    except BadData:
                        raise ValueError("This preview has expired. Generate a new preview.") from None
                    entries = plan["entries"]
                    fingerprint = team_duty.comp_plan_key(revision, roster, state["settings"], entries)
                    if plan["team"] != team or plan["period"] != period or plan["key"] != fingerprint:
                        raise ValueError("The roster or published calls changed. Generate a new preview.")
                    if not entries:
                        raise ValueError("This preview has no assignments to apply.")
                    for item in entries:
                        person = roster["directory"][item["member"]]
                        entry = team_duty.make_entry(person, "comp", item["session"], item["date"])
                        entry["source"] = "auto"
                        state["entries"][uuid.uuid4().hex] = entry
                    team_duty.save_roster(team, revision, state)
                    flash(f"Applied {len(entries)} compensatory leave assignments.", "success")
                    return redirect(page_url)
                else:
                    team_duty.edit_roster(state, roster, month, action, request.form)
                    team_duty.save_roster(team, revision, state)
                    flash("Team duty roster saved.", "success")
                    return redirect(page_url)
            except ValueError as error:
                get_db().rollback()
                flash(str(error), "warning")
                return redirect(page_url)

        return render_template(
            "team_duty.html", team=team, month=month, period=period, page_url=page_url,
            previous_month=previous_month.strftime("%Y-%m"), next_month=next_month.strftime("%Y-%m"),
            revision=revision, state=state, roster=roster, published=published, preview=preview,
            public_holidays=holidays.HK(years=[month.year]), duty=team_duty,
            today=datetime.date.today(),
        )

    @app.route('/save_surgeon_call_credits', methods=['POST'])
    @admin_required
    def save_surgeon_call_credits():
        data = request.get_json() or {}
        raw_credits = data.get("credits") or {}
        surgeons = get_all_surgeons()
        valid_ids = {int(s["id"]) for s in surgeons if s.get("id") is not None}
        payload = {}
        for sid_raw, row in raw_credits.items():
            try:
                sid = int(sid_raw)
            except Exception:
                continue
            if sid not in valid_ids:
                continue
            row = row or {}

            # New semantics: signed value (negative=fewer calls, positive=more calls).
            if "call_credit" in row:
                try:
                    signed_credit = int(row.get("call_credit", 0))
                except Exception:
                    return jsonify({"error": f"Invalid call_credit for surgeon {sid}"}), 400
                less_credit = max(0, -signed_credit)
                more_credit = max(0, signed_credit)
            else:
                # Backward compatibility with older split payload shape.
                try:
                    less_credit = int(row.get("less_calls_credit", 0))
                except Exception:
                    return jsonify({"error": f"Invalid less_calls_credit for surgeon {sid}"}), 400
                try:
                    more_credit = int(row.get("more_calls_credit", 0))
                except Exception:
                    return jsonify({"error": f"Invalid more_calls_credit for surgeon {sid}"}), 400
                if less_credit < 0 or more_credit < 0:
                    return jsonify({"error": f"Credits must be non-negative for surgeon {sid}"}), 400
            payload[sid] = {
                "less_calls_credit": less_credit,
                "more_calls_credit": more_credit,
            }

        get_db().commit()
        update_surgeon_manual_call_credits(payload)
        return jsonify({"ok": True, "updated": len(payload)})

    @app.route('/export_schedule', methods=['POST'])
    @admin_required
    def export_schedule():
        year = int(request.form['year'])
        month = int(request.form['month'])
        sched_json = request.form.get('schedule_json')
        if not sched_json:
            flash("Nothing to export!", "error")
            return redirect(url_for('new_schedule', year=year, month=month))

        return schedule_workbook(year, month, json.loads(sched_json))

    @app.get('/schedule_versions/<int:version_id>/excel')
    @admin_required
    def download_version(version_id):
        row = get_db().execute(text(
            "SELECT year,month,schedule_data FROM saved_schedule_versions WHERE id=:id"
        ), {'id': version_id}).mappings().first()
        if not row:
            abort(404)
        result = schedule_workbook(row['year'], row['month'], coerce_json_column(row['schedule_data']))
        result.headers['Cache-Control'] = 'private, no-store'
        return result

    def schedule_workbook(year, month, schedule):
        import pandas as pd

        # 2) Build schedule DataFrame
        df_sched = (
            pd.DataFrame.from_dict(schedule, orient='index')
            .rename_axis('Date')
            .reset_index()
        )
        cols = ['Date','1A','1B','Urology','2A','2B','3','4']
        for c in cols:
            if c not in df_sched.columns:
                df_sched[c] = None
        df_sched = df_sched[cols]

        # 3) Compute per-surgeon stats
        level_ranks = {"1A":1,"1B":1,"Urology":2,"2A":3,"2B":4,"3":5,"4":6}
        stats = {}
        from scheduling_rules import is_weekend_or_holiday
        weekend = set(d for d in schedule if is_weekend_or_holiday(d))
        for date, assigns in schedule.items():
            is_wk = date in weekend
            counted_today = set()
            for lvl, name in assigns.items():
                if not name:
                    continue
                rec = stats.setdefault(name, {"total_calls":0,"weekend_calls":0,"min_level_rank":None})
                if name not in counted_today:
                    rec["total_calls"] += 1
                    if is_wk:
                        rec["weekend_calls"] += 1
                    counted_today.add(name)
                rank = level_ranks.get(lvl,99)
                if rec["min_level_rank"] is None or rank < rec["min_level_rank"]:
                    rec["min_level_rank"] = rank
        df_stats = (
            pd.DataFrame([
                {"Surgeon": name,
                 "Total Calls": v["total_calls"],
                 "Weekend Calls": v["weekend_calls"],
                 "Min Level Rank": v["min_level_rank"]}
                for name,v in stats.items()
            ], columns=["Surgeon", "Total Calls", "Weekend Calls", "Min Level Rank"])
            .sort_values(["Min Level Rank","Surgeon"])
            .reset_index(drop=True)
        )

        # 3b) Compute Half-Year (H1/H2-to-date including current month) per-group totals
        df_hy_stats = None
        try:
            from helper import get_published_schedule_version, get_all_surgeons, parse_call_levels, get_level2_group
            surgeons_list = get_all_surgeons()
            # Determine half-year months
            if 1 <= month <= 6:
                hy_months = list(range(1, month + 1))
            else:
                hy_months = list(range(7, month + 1))
            # Aggregate level counts per surgeon name
            levels = ["1A","1B","Urology","2A","2B","3","4"]
            hy_level_counts = {}
            # Per-day deduplicated Level-1 days: a surgeon on both 1A and 1B the
            # same day (e.g. urology mirror) counts ONCE toward the G1 cohort.
            hy_level1_days = {}
            def add_count(nm, lvl):
                if not nm:
                    return
                rec = hy_level_counts.setdefault(nm, {L:0 for L in levels})
                if lvl in rec:
                    rec[lvl] += 1
            def add_level1_day(assigns):
                names = set()
                for L in ("1A", "1B"):
                    nm = assigns.get(L)
                    if nm:
                        names.add(nm)
                for nm in names:
                    hy_level1_days[nm] = hy_level1_days.get(nm, 0) + 1
            # Prior months (published schedules)
            for m in [m for m in hy_months if m != month]:
                prev = get_published_schedule_version(year, m)
                if not prev:
                    continue
                for _, assigns in (prev or {}).items():
                    if not isinstance(assigns, dict):
                        continue
                    for L in levels:
                        add_count(assigns.get(L), L)
                    add_level1_day(assigns)
            # Current month (use in-memory schedule)
            for _, assigns in schedule.items():
                if not isinstance(assigns, dict):
                    continue
                for L in levels:
                    add_count(assigns.get(L), L)
                add_level1_day(assigns)

            # Group membership by surgeon name
            def has_level(s, L):
                return L in parse_call_levels(s.get('call_levels',''))
            group1_names = sorted({s['name'] for s in surgeons_list if (has_level(s,'1A') or has_level(s,'1B'))})
            l2_union_names = sorted({s['name'] for s in surgeons_list if get_level2_group(s) in (1,2,3)})
            group4_level_names = sorted({s['name'] for s in surgeons_list if has_level(s,'4')})
            group4_l2_names = sorted({s['name'] for s in surgeons_list if get_level2_group(s) == 4})
            level34_names = sorted({
                s['name'] for s in surgeons_list
                if has_level(s, '3') and has_level(s, '4')
            })
            s3_union_names = sorted({
                s['name'] for s in surgeons_list
                if (has_level(s,'3') or s['name'] in group4_l2_names) and s['name'] not in level34_names
            })

            # Per-surgeon half-year totals per fairness group
            g1_total = {}
            g2_total = {}
            g3_total = {}
            g4_total = {}
            for nm, lc in hy_level_counts.items():
                g1_total[nm] = int(hy_level1_days.get(nm, 0))
                g2_total[nm] = int(lc.get('2A',0) + lc.get('2B',0))
                g3_extra_2b = lc.get('2B',0) if nm in group4_l2_names else 0
                g3_total[nm] = int(lc.get('3',0) + g3_extra_2b)
                g4_extra_3 = lc.get('3',0) if nm in level34_names else 0
                g4_total[nm] = int(lc.get('4',0) + g4_extra_3)

            # Group averages (consider only cohort members)
            def avg(vals):
                vals = [v for v in vals if isinstance(v, (int, float))]
                return (sum(vals)/len(vals)) if vals else 0.0
            avg_g1 = avg([g1_total.get(nm,0) for nm in group1_names])
            avg_g2 = avg([g2_total.get(nm,0) for nm in l2_union_names])
            avg_g3 = avg([g3_total.get(nm,0) for nm in s3_union_names])
            avg_g4 = avg([g4_total.get(nm,0) for nm in group4_level_names])

            # Build one-column stats with grouped sections
            rows = []
            def add_group(section_name, members, getter, avg_val):
                for nm in members:
                    rows.append({"Surgeon": nm, "Group": section_name, "Number of past calls": int(getter(nm))})
                # average row
                rows.append({"Surgeon": f"Average ({section_name})", "Group": section_name, "Number of past calls": avg_val})
                # spacer
                rows.append({"Surgeon": "", "Group": "", "Number of past calls": ""})

            add_group("G1 (1A+1B)", group1_names, lambda nm: g1_total.get(nm,0), avg_g1)
            add_group("G2 (2A+2B)", l2_union_names, lambda nm: g2_total.get(nm,0), avg_g2)
            add_group("G3 (3 + 2B if grp4)", s3_union_names, lambda nm: g3_total.get(nm,0), avg_g3)
            add_group("G4 (4 +3 if 3+4)", group4_level_names, lambda nm: g4_total.get(nm,0), avg_g4)

            import pandas as _pd
            df_hy_stats = _pd.DataFrame(rows)
        except Exception:
            df_hy_stats = None

        # 4) Build unavailability DataFrame
        availability = get_availability_requests()
        surgeons = get_all_surgeons()
        id_to_name = {s['id']: s['name'] for s in surgeons}
        data_unav = []
        for sid, reqs in availability.items():
            for req in reqs:
                if req['date'] in schedule:
                    data_unav.append({
                        'Surgeon': id_to_name.get(sid, ''),
                        'Date': req['date'],
                        'Type': req['request_type']
                    })
        df_unav = pd.DataFrame(data_unav)

        # 5) Gather public holidays
        hk_h = holidays.HK(years=[year])
        ph = {d.isoformat() for d in hk_h if d.year == year and d.month == month}

        # 6) Write to Excel with formatting
        bio = io.BytesIO()
        with pd.ExcelWriter(bio, engine='openpyxl') as writer:
            df_sched.to_excel(writer, sheet_name='Call Schedule', index=False)
            df_stats.to_excel(writer, sheet_name='Monthly Stats', index=False)
            df_unav.to_excel(writer, sheet_name='Unavailability', index=False)

            wb = writer.book
            from openpyxl.styles import Font, PatternFill, Alignment
            # Style Call Schedule sheet
            ws1 = writer.sheets['Call Schedule']
            header_font = Font(bold=True, size=12)
            weekend_fill = PatternFill(start_color='FFF2CC', end_color='FFF2CC', fill_type='solid')
            ph_fill = PatternFill(start_color='D9E1F2', end_color='D9E1F2', fill_type='solid')

            # Format header
            for cell in ws1[1]:
                cell.font = header_font
                cell.alignment = Alignment(horizontal='center')
            # Format rows
            for row in ws1.iter_rows(min_row=2, max_row=ws1.max_row, min_col=1, max_col=1):
                cell = row[0]
                date_str = cell.value
                try:
                    dt = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
                except:
                    continue
                fill = weekend_fill if dt.weekday() >= 5 else (ph_fill if date_str in ph else None)
                if fill:
                    for c in ws1[cell.row]:
                        c.fill = fill
            # Adjust column widths
            for col in ws1.columns:
                max_length = max(len(str(cell.value)) for cell in col)
                ws1.column_dimensions[col[0].column_letter].width = max_length + 2

            # Apply simple styling to other sheets (headers bold)
            for name in ['Monthly Stats', 'Unavailability']:
                ws = writer.sheets[name]
                for cell in ws[1]:
                    cell.font = header_font
                    cell.alignment = Alignment(horizontal='center')

            # Append Half-Year grouped stats to the right of Monthly Stats table in one column
            if df_hy_stats is not None:
                ws_ms = writer.sheets['Monthly Stats']
                start_row = 1
                start_col = ws_ms.max_column + 2  # leave one blank column
                # Header for the single column
                ws_ms.cell(row=start_row, column=start_col, value='Number of past calls').font = header_font
                ws_ms.cell(row=start_row, column=start_col).alignment = Alignment(horizontal='center')
                # Group averages map for coloring
                avg_map = {
                    'G1 (1A+1B)': avg_g1 if 'avg_g1' in locals() else 0.0,
                    'G2 (2A+2B)': avg_g2 if 'avg_g2' in locals() else 0.0,
                    'G3 (3 + 2B if grp4)': avg_g3 if 'avg_g3' in locals() else 0.0,
                    'G4 (4 +3 if 3+4)': avg_g4 if 'avg_g4' in locals() else 0.0,
                }
                green_fill = PatternFill(start_color='C6EFCE', end_color='C6EFCE', fill_type='solid')
                red_fill = PatternFill(start_color='FFC7CE', end_color='FFC7CE', fill_type='solid')
                # Build row map by group to align with existing stats order
                # Create a mapping surgeon -> number of past calls and surgeon -> group label
                hy_map = {}
                group_map = {}
                for _, row in df_hy_stats.iterrows():
                    nm = row.get('Surgeon')
                    grp = row.get('Group')
                    if nm and not (isinstance(nm, str) and nm.startswith('Average (')):
                        hy_map[nm] = row.get('Number of past calls')
                        group_map[nm] = grp
                # Write aligned values next to existing table
                # Find Surgeon column in Monthly Stats
                hdr_to_col = {ws_ms.cell(row=1, column=c).value: c for c in range(1, ws_ms.max_column+1)}
                col_surgeon = hdr_to_col.get('Surgeon')
                r = 2
                while r <= ws_ms.max_row:
                    nm = ws_ms.cell(row=r, column=col_surgeon).value if col_surgeon else None
                    val = hy_map.get(nm)
                    ws_ms.cell(row=r, column=start_col, value=val if val is not None else "")
                    # Color row based on group average
                    try:
                        grp = group_map.get(nm)
                        if grp and isinstance(val, (int, float)):
                            avg_val = avg_map.get(grp, 0.0)
                            cell = ws_ms.cell(row=r, column=start_col)
                            if val < avg_val:
                                cell.fill = green_fill
                            elif val > avg_val:
                                cell.fill = red_fill
                    except Exception:
                        pass
                    r += 1
                # Insert an Average row after each group's last row
                group_last_row = {}
                for rr in range(2, ws_ms.max_row + 1):
                    nm_rr = ws_ms.cell(row=rr, column=col_surgeon).value if col_surgeon else None
                    grp_rr = group_map.get(nm_rr)
                    if grp_rr:
                        group_last_row[grp_rr] = rr
                groups_in_order = [
                    ('G1 (1A+1B)', avg_g1 if 'avg_g1' in locals() else 0.0),
                    ('G2 (2A+2B)', avg_g2 if 'avg_g2' in locals() else 0.0),
                    ('G3 (3 + 2B if grp4)', avg_g3 if 'avg_g3' in locals() else 0.0),
                    ('G4 (4 +3 if 3+4)', avg_g4 if 'avg_g4' in locals() else 0.0),
                ]
                to_insert = [(group_last_row[g], g, a) for g, a in groups_in_order if g in group_last_row]
                to_insert.sort(key=lambda x: x[0], reverse=True)
                for base_row, grp_label, avg_val in to_insert:
                    insert_at = base_row + 1
                    ws_ms.insert_rows(insert_at, amount=1)
                    c_lbl = ws_ms.cell(row=insert_at, column=col_surgeon or 1, value=f"Average ({grp_label})")
                    c_lbl.font = header_font
                    ws_ms.cell(row=insert_at, column=start_col, value=avg_val)
                # Autosize the appended single column width
                col_cells = [ws_ms.cell(row=i, column=start_col) for i in range(1, ws_ms.max_row + 1)]
                max_len = max(len(str(c.value)) if c.value is not None else 0 for c in col_cells)
                ws_ms.column_dimensions[col_cells[0].column_letter].width = max_len + 2

        bio.seek(0)
        filename = f"call_list_{year}_{month:02d}.xlsx"
        return send_file(
            bio,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )


    @app.route('/')
    def index():
        year_sel, month_sel = get_year_month()
        db = get_db()
        row = db.execute(
            text("SELECT * FROM saved_schedule WHERE year = :year AND month = :month"),
            {"year": year_sel, "month": month_sel}
        ).fetchone()
        if row:
            return redirect(url_for('saved_schedule', year=year_sel, month=month_sel))
        else:
            return redirect(url_for('saved_schedule', year=year_sel, month=month_sel))

    @app.route('/help', methods=['GET'])
    def user_help():
        try:
            return render_template('user_help.html')
        except TemplateNotFound:
            # Fallback prevents a hard 500 if template deployment lags code.
            return (
                "<h1>Help page unavailable</h1>"
                "<p>The help content is temporarily unavailable. "
                "Please refresh in a moment or contact the administrator.</p>"
            ), 503

    @app.route('/export_requests', methods=['POST'])
    @admin_required
    def export_requests():
        from datetime import date

        try:
            year = int(request.form.get("year"))
            month = int(request.form.get("month"))
            date(year, month, 1)
        except (TypeError, ValueError, OverflowError):
            flash("Invalid year or month provided.", category="error")
            return redirect(url_for('availability'))

        import calendar as _cal
        from openpyxl import Workbook
        from openpyxl.comments import Comment
        from openpyxl.styles import PatternFill, Font, Alignment, Border, Side

        num_days = _cal.monthrange(year, month)[1]
        days = [date(year, month, d) for d in range(1, num_days + 1)]

        hk_h = holidays.HK(years=[year])
        holiday_dates = {d for d in hk_h if d.year == year and d.month == month}
        weekend_idx = {d.day for d in days if d.weekday() >= 5}

        all_surgeons = get_all_surgeons()
        level_rank = {"1A": 1, "1B": 1, "Urology": 2, "2A": 3, "2B": 4, "3": 5, "4": 6}

        def get_call_rank(call_levels):
            levels = parse_call_levels(call_levels or "")
            if not levels:
                return 99
            return min(level_rank.get(l, 99) for l in levels)

        def call_levels_label(call_levels):
            levels = parse_call_levels(call_levels or "")
            return ",".join(sorted(levels, key=lambda l: level_rank.get(l, 99))) if levels else ""

        # Use the calendar's effective requests, including no-calls from next
        # month's leave. Leave takes precedence on overlapping days.
        priority = {"no_call": 1, "study_leave": 2, "unavailable": 3}
        day_numbers = {day.isoformat(): day.day for day in days}
        marks = {}
        for sid, requests in get_availability_requests().items():
            for item in requests:
                day = day_numbers.get(item["date"])
                kind = item["request_type"]
                if day is None or kind not in priority:
                    continue
                previous = marks.get((sid, day))
                if not previous or priority[kind] > priority[previous["request_type"]]:
                    marks[sid, day] = item

        # Shared styles
        dark_red = PatternFill(start_color="8B0000", end_color="8B0000", fill_type="solid")
        orange_fill = PatternFill(start_color="FFD580", end_color="FFD580", fill_type="solid")
        green_fill = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
        weekend_fill = PatternFill(start_color="D3D3D3", end_color="D3D3D3", fill_type="solid")
        holiday_fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        pct_green = PatternFill(start_color="28A745", end_color="28A745", fill_type="solid")
        pct_yellow = PatternFill(start_color="FFC107", end_color="FFC107", fill_type="solid")
        pct_red = PatternFill(start_color="DC3545", end_color="DC3545", fill_type="solid")
        header_font = Font(bold=True)
        summary_font = Font(bold=True, size=10)
        white_font = Font(bold=True, color="FFFFFF")
        center = Alignment(horizontal="center", vertical="center")
        thin_border_top = Border(top=Side(style='thin'))

        def _write_header(ws):
            ws.cell(row=1, column=1, value="Surgeon")
            ws.cell(row=1, column=2, value="Levels")
            for d in range(1, num_days + 1):
                ws.cell(row=1, column=2 + d, value=d)
            for cell in ws[1]:
                cell.font = header_font
                cell.alignment = center

        def _apply_weekend_holiday_bg(ws, last_row):
            for d in range(1, num_days + 1):
                col_idx = 2 + d
                the_date = date(year, month, d)
                base_fill = None
                if the_date in holiday_dates:
                    base_fill = holiday_fill
                elif d in weekend_idx:
                    base_fill = weekend_fill
                if base_fill:
                    for r in range(2, last_row + 1):
                        c = ws.cell(row=r, column=col_idx)
                        if c.fill == PatternFill():
                            c.fill = base_fill

        def _fill_marks(ws, surgeon_id_to_row):
            for (sid, d), item in marks.items():
                row = surgeon_id_to_row.get(sid)
                if not row:
                    continue
                rtype = item["request_type"]
                cell = ws.cell(row=row, column=2 + d)
                if rtype == 'unavailable':
                    cell.value = 'U'
                    cell.fill = dark_red
                    cell.font = white_font
                elif rtype == 'no_call':
                    cell.value = 'N'
                    cell.fill = orange_fill
                    if item.get('automatic'):
                        cell.comment = Comment(f"Automatic no call before leave on {item['source_date']}.", "Call List")
                elif rtype == 'study_leave':
                    cell.value = 'SL'
                    cell.fill = green_fill
                cell.alignment = center

        def _autosize(ws):
            for col in ws.columns:
                max_len = 0
                col_letter = col[0].column_letter
                for cell in col:
                    if cell.value is not None:
                        max_len = max(max_len, len(str(cell.value)))
                ws.column_dimensions[col_letter].width = min(18, max(6, max_len + 2))

        # ---- Tab 1: By Team → Level ----
        surgeons_team = sorted(all_surgeons, key=lambda s: (
            (s.get('team') or 'zzz'),
            get_call_rank(s.get('call_levels')),
            s.get('name', '').lower()
        ))
        wb = Workbook()
        ws1 = wb.active
        ws1.title = "By Team"
        _write_header(ws1)

        id_to_row_t = {}
        row_cursor = 2
        prev_team = None
        for s in surgeons_team:
            team = s.get('team')
            if prev_team is not None and team != prev_team:
                row_cursor += 1
            id_to_row_t[s['id']] = row_cursor
            ws1.cell(row=row_cursor, column=1, value=f"{team or ''} - {s.get('name')}")
            ws1.cell(row=row_cursor, column=2, value=call_levels_label(s.get('call_levels')))
            row_cursor += 1
            prev_team = team
        last_row_t = row_cursor - 1

        _fill_marks(ws1, id_to_row_t)
        _apply_weekend_holiday_bg(ws1, last_row_t)
        _autosize(ws1)

        # ---- Tab 2: By Level → Team (with availability % summary rows) ----
        surgeons_level = sorted(all_surgeons, key=lambda s: (
            get_call_rank(s.get('call_levels')),
            (s.get('team') or 'zzz'),
            s.get('name', '').lower()
        ))
        ws2 = wb.create_sheet("By Level")
        _write_header(ws2)

        id_to_row_l = {}
        summary_rows = []
        row_cursor = 2
        prev_rank = None
        group_start = 2
        group_ids = []

        for s in surgeons_level:
            rank = get_call_rank(s.get('call_levels'))
            if prev_rank is not None and rank != prev_rank:
                summary_rows.append((row_cursor, list(group_ids), prev_rank))
                row_cursor += 1
                row_cursor += 1
                group_ids = []
                group_start = row_cursor
            id_to_row_l[s['id']] = row_cursor
            ws2.cell(row=row_cursor, column=1, value=f"{s.get('name')} ({s.get('team') or ''})")
            ws2.cell(row=row_cursor, column=2, value=call_levels_label(s.get('call_levels')))
            group_ids.append(s['id'])
            row_cursor += 1
            prev_rank = rank

        if group_ids:
            summary_rows.append((row_cursor, list(group_ids), prev_rank))
            row_cursor += 1

        last_row_l = row_cursor - 1

        _fill_marks(ws2, id_to_row_l)

        rank_to_label = {}
        for lvl, rk in level_rank.items():
            rank_to_label.setdefault(rk, []).append(lvl)
        for rk in rank_to_label:
            rank_to_label[rk] = "/".join(sorted(rank_to_label[rk]))

        for summary_row, sids, rank_val in summary_rows:
            pool_size = len(sids)
            label = rank_to_label.get(rank_val, "Other")
            ws2.cell(row=summary_row, column=1, value=f"% Available ({label})")
            ws2.cell(row=summary_row, column=1).font = summary_font
            ws2.cell(row=summary_row, column=1).border = thin_border_top

            for d in range(1, num_days + 1):
                unavail_count = sum(1 for sid in sids if (sid, d) in marks)
                avail_pct = ((pool_size - unavail_count) / pool_size * 100) if pool_size > 0 else 0
                cell = ws2.cell(row=summary_row, column=2 + d)
                cell.value = f"{avail_pct:.0f}%"
                cell.alignment = center
                cell.font = summary_font
                cell.border = thin_border_top
                if avail_pct > 50:
                    cell.fill = pct_green
                    cell.font = Font(bold=True, color="FFFFFF", size=10)
                elif avail_pct > 25:
                    cell.fill = pct_yellow
                else:
                    cell.fill = pct_red
                    cell.font = Font(bold=True, color="FFFFFF", size=10)

        _apply_weekend_holiday_bg(ws2, last_row_l)
        _autosize(ws2)

        # ---- Tab 3: By Name (A-Z) ----
        surgeons_name = sorted(all_surgeons, key=lambda s: s.get('name', '').lower())
        ws3 = wb.create_sheet("By Name")
        _write_header(ws3)

        id_to_row_n = {}
        row_cursor = 2
        for s in surgeons_name:
            id_to_row_n[s['id']] = row_cursor
            ws3.cell(row=row_cursor, column=1, value=s.get('name'))
            ws3.cell(row=row_cursor, column=2, value=call_levels_label(s.get('call_levels')))
            row_cursor += 1
        last_row_n = row_cursor - 1

        _fill_marks(ws3, id_to_row_n)
        _apply_weekend_holiday_bg(ws3, last_row_n)
        _autosize(ws3)

        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        filename = f"requests_matrix_{year}_{month:02d}.xlsx"
        return send_file(
            out,
            as_attachment=True,
            download_name=filename,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

    @app.route('/eligible_for_day')
    @admin_required
    def eligible_for_day():
        # Return per-level eligible candidate lists for the given date based on availability/no_call only
        day = request.args.get('day')
        try:
            target = datetime.date.fromisoformat(day)
        except Exception:
            return jsonify({"error": "Invalid day"}), 400
        surgeons = get_all_surgeons()
        availability = get_availability_requests()
        # parse levels
        def has_level(s, lvl):
            return lvl in parse_call_levels(s.get('call_levels',''))
        result = {lvl: [] for lvl in ["1A","1B","Urology","2A","2B","3","4"]}
        for lvl in result.keys():
            for s in surgeons:
                if not has_level(s, lvl):
                    continue
                sid = s['id']
                # exclude if unavailable/no_call exactly on target day
                bad = False
                for req in availability.get(sid, []):
                    raw = req.get('date')
                    d = raw if isinstance(raw, datetime.date) else None
                    if not d:
                        try:
                            d = datetime.date.fromisoformat(raw)
                        except Exception:
                            continue
                if d == target and req.get('request_type') in ('unavailable','study_leave','no_call'):
                        bad = True
                        break
                if not bad:
                    result[lvl].append({"id": sid, "name": s['name']})
        return jsonify(result)

    @app.route('/eligible_for_month')
    @admin_required
    def eligible_for_month():
        try:
            year = int(request.args.get('year'))
            month = int(request.args.get('month'))
        except Exception:
            return jsonify({"error": "Invalid parameters"}), 400
        import calendar as _cal
        num_days = _cal.monthrange(year, month)[1]
        days = [datetime.date(year, month, d) for d in range(1, num_days + 1)]
        surgeons = get_all_surgeons()
        availability = get_availability_requests()
        # Precompute blocked days per surgeon (unavailable or no_call in this month)
        blocked = {}
        for s in surgeons:
            sid = s['id']
            bset = set()
            for req in availability.get(sid, []):
                raw = req.get('date')
                d = raw if isinstance(raw, datetime.date) else None
                if not d:
                    try:
                        d = datetime.date.fromisoformat(raw)
                    except Exception:
                        continue
                if d.year == year and d.month == month and req.get('request_type') in ('unavailable', 'study_leave', 'no_call'):
                    bset.add(d)
            blocked[sid] = bset
        # Precompute level eligibility per surgeon
        def has_level(s, lvl):
            return lvl in parse_call_levels(s.get('call_levels',''))
        levels = ["1A","1B","Urology","2A","2B","3","4"]
        base_by_level = {lvl: [s for s in surgeons if has_level(s, lvl)] for lvl in levels}
        # Build response map
        res = {}
        for d in days:
            dkey = d.isoformat()
            res[dkey] = {}
            for lvl in levels:
                elig = []
                for s in base_by_level[lvl]:
                    if d not in blocked.get(s['id'], set()):
                        elig.append({"id": s['id'], "name": s['name']})
                res[dkey][lvl] = elig
        return jsonify(res)

    # Provide surgeon id/name lookup for UI reconciliation
    @app.route('/surgeons_lookup')
    @admin_required
    def surgeons_lookup():
        surgeons = get_all_surgeons()
        by_id = {int(s['id']): s['name'] for s in surgeons}
        by_name = {s['name']: int(s['id']) for s in surgeons}
        return jsonify({"by_id": by_id, "by_name": by_name})

    @app.route('/edit_month_data')
    @admin_required
    def edit_month_data():
        """Comprehensive data for the edit/publish page: eligibility, availability details, surgeon list, prior-month carry-over."""
        try:
            year = int(request.args.get('year'))
            month = int(request.args.get('month'))
        except Exception:
            return jsonify({"error": "Invalid parameters"}), 400

        import calendar as _cal
        num_days = _cal.monthrange(year, month)[1]
        days = [datetime.date(year, month, d) for d in range(1, num_days + 1)]
        surgeons = get_all_surgeons()
        availability = get_availability_requests()

        blocked = {}
        blocked_reasons = {}
        for s in surgeons:
            sid = s['id']
            bset = set()
            rmap = {}
            for req in availability.get(sid, []):
                raw = req.get('date')
                d = raw if isinstance(raw, datetime.date) else None
                if not d:
                    try:
                        d = datetime.date.fromisoformat(raw)
                    except Exception:
                        continue
                if d.year == year and d.month == month:
                    rtype = req.get('request_type', '')
                    if rtype in ('unavailable', 'study_leave', 'no_call'):
                        bset.add(d)
                        rmap[d.isoformat()] = rtype
            blocked[sid] = bset
            blocked_reasons[sid] = rmap

        def has_level(s, lvl):
            return lvl in parse_call_levels(s.get('call_levels', ''))

        levels = ["1A", "1B", "2A", "2B", "3", "4"]
        base_by_level = {lvl: [s for s in surgeons if has_level(s, lvl)] for lvl in levels}

        eligibility = {}
        avail_map = {}
        for d in days:
            dkey = d.isoformat()
            eligibility[dkey] = {}
            day_avail = {}
            for s in surgeons:
                sid = s['id']
                reason = blocked_reasons.get(sid, {}).get(dkey)
                day_avail[str(sid)] = reason if reason else "available"
            avail_map[dkey] = day_avail
            for lvl in levels:
                elig = []
                for s in base_by_level[lvl]:
                    if d not in blocked.get(s['id'], set()):
                        elig.append({"id": s['id'], "name": s['name']})
                eligibility[dkey][lvl] = elig

        all_surgeons_list = [
            {"id": s['id'], "name": s['name'],
             "call_levels": s.get('call_levels', ''),
             "team": s.get('team', '')}
            for s in surgeons
        ]

        prior = get_prior_last_two(year, month)

        from helper import get_horizon_prior_levels_and_credit
        _horizon_prior = get_horizon_prior_levels_and_credit(year, month, surgeons=surgeons)
        _raw_prior_levels = (_horizon_prior or {}).get("prior_levels", {}) or {}
        horizon_prior_levels = {
            lvl: {int(k): int(v) for k, v in (counts or {}).items()}
            for lvl, counts in _raw_prior_levels.items()
            if lvl in ("1A", "2A", "2B")
        }

        hk_h = holidays.HK(years=[year])
        public_holidays_list = sorted(
            d.isoformat() for d in hk_h
            if d.year == year and d.month == month
        )

        return jsonify({
            "eligibility": eligibility,
            "availability": avail_map,
            "all_surgeons": all_surgeons_list,
            "prior_last_two": prior,
            "public_holidays": public_holidays_list,
            "horizon_prior_levels": horizon_prior_levels,
        })

    #############################################
    # Delete Surgeon Endpoint
    #############################################

    @app.route('/surgeons/delete/<int:surgeon_id>', methods=['POST'])
    @admin_required
    def delete_surgeon(surgeon_id):
        db = get_db()
        with db.begin():
            delete_availability_requests(db, surgeon_id)
            # Then delete the surgeon:
            db.execute(
                text("DELETE FROM surgeons WHERE id = :sid"),
                {"sid": surgeon_id}
            )
            flash("Surgeon deleted successfully.", "success")
            return redirect(url_for('list_surgeons'))


    #############################################
    # Stats endpoint
    #############################################

    @app.route('/stats', methods=['GET'])
    @admin_required
    def stats():
        import datetime
        # Get the start and end period from query parameters.
        try:
            start_year = int(request.args.get('start_year', datetime.date.today().year))
            start_month = int(request.args.get('start_month', datetime.date.today().month))
            end_year = int(request.args.get('end_year', datetime.date.today().year))
            end_month = int(request.args.get('end_month', datetime.date.today().month))
        except ValueError:
            flash("Invalid date range provided.")
            return redirect(url_for('stats'))
        
        # Count the public versions used by the current scheduling workflow.
        db = get_db()
        # One simple way: only include records where (year, month) is within the selected range.
        # Here we compare first by year, then by month.
        stmt = text(f"""
            SELECT year, month, schedule_data
            FROM saved_schedule_versions AS saved
            WHERE published = {sql_true()}
            AND version = (
                SELECT MAX(other.version) FROM saved_schedule_versions AS other
                WHERE other.year=saved.year AND other.month=saved.month
                AND other.published = {sql_true()}
            )
            AND (year > :sy OR (year = :sy AND month >= :sm))
            AND (year < :ey OR (year = :ey AND month <= :em))
            ORDER BY year, month
        """)
        result  = db.execute(stmt, {
            "sy": start_year, "sm": start_month,
            "ey": end_year,   "em": end_month
        })
        records = result.mappings().all()
        
        # Define mapping for call level ranking.
        level_ranks = {
            "1A": 1,
            "1B": 1,
            "Urology": 2,
            "2A": 3,
            "2B": 4,
            "3": 5,
            "4": 6
        }
        
        # Initialize dictionary to aggregate stats for each surgeon.
        # We use surgeon names as keys.
        stats_dict = {}
        
        for row in records:
            raw = row["schedule_data"]
            # raw might already be a dict (Postgres JSONB) or a JSON string
            try:
                sched = raw if isinstance(raw, dict) else json.loads(raw)
            except Exception:
                # skip corrupted entries
                continue

            for day_str, assigns in sched.items():
                try:
                    d = datetime.date.fromisoformat(day_str)
                except Exception:
                    continue
                from scheduling_rules import is_weekend_or_holiday
                is_weekend = is_weekend_or_holiday(d)
                counted_today = set()
                for lvl, surgeon in assigns.items():
                    if not surgeon:
                        continue
                    rec = stats_dict.setdefault(surgeon, {
                        "total_calls": 0,
                        "weekend_calls": 0,
                        "min_level_rank": None
                    })
                    if surgeon not in counted_today:
                        rec["total_calls"] += 1
                        if is_weekend:
                            rec["weekend_calls"] += 1
                        counted_today.add(surgeon)
                    rank = level_ranks.get(lvl, 99)
                    if rec["min_level_rank"] is None or rank < rec["min_level_rank"]:
                        rec["min_level_rank"] = rank

        # Turn into a sorted list for the template
        stats_list = sorted(
            [
                {
                    "surgeon": name,
                    "total_calls": data["total_calls"],
                    "weekend_calls": data["weekend_calls"],
                    "min_level_rank": data["min_level_rank"]
                }
                for name, data in stats_dict.items()
            ],
            key=lambda x: (x["min_level_rank"], x["surgeon"].lower())
        )

        return render_template(
            'stats.html',
            stats=stats_list,
            start_year=start_year,
            start_month=start_month,
            end_year=end_year,
            end_month=end_month
        )

    #############################################
    # Edit and Publish (Versioned schedules)
    #############################################



    @app.route('/rename_schedule_version', methods=['POST'])
    @admin_required
    def rename_schedule_version():
        data = request.get_json() or {}
        try:
            year = int(data.get('year'))
            month = int(data.get('month'))
            version = int(data.get('version'))
            version_name = str(data.get('version_name') or '').strip()
        except Exception:
            return jsonify({"error": "Invalid payload"}), 400
        if not version_name:
            return jsonify({"error": "Version name cannot be empty"}), 400
        db = get_db()
        with db.begin():
            res = db.execute(
                text(
                    f"UPDATE saved_schedule_versions "
                    f"SET version_name = :vn, updated_at = {sql_now()} "
                    f"WHERE year=:y AND month=:m AND version=:v"
                ),
                {"vn": version_name, "y": year, "m": month, "v": version}
            )
        if res.rowcount == 0:
            return jsonify({"error": "Version not found"}), 404
        return jsonify({"ok": True, "version": version, "version_name": version_name})


    @app.route('/delete_schedule_version', methods=['POST'])
    @admin_required
    def delete_schedule_version():
        data = request.get_json() or {}
        try:
            year = int(data.get('year'))
            month = int(data.get('month'))
            version = int(data.get('version'))
            version_id = int(data['version_id']) if 'version_id' in data else None
        except Exception:
            return jsonify({"error": "Invalid payload"}), 400
        db = get_db()
        with db.begin():
            params = {"y": year, "m": month, "v": version}
            lock = " FOR UPDATE" if db.dialect.name == "postgresql" else ""
            row = db.execute(text(
                "SELECT id, published FROM saved_schedule_versions "
                "WHERE year=:y AND month=:m AND version=:v" + lock
            ), params).mappings().first()
            if not row:
                return jsonify(error="Version not found."), 404
            if row["published"]:
                return jsonify(error="The published call list is protected. Publish another version first."), 409
            if version_id is not None and version_id != row["id"]:
                return jsonify(error="This version was replaced. Reopen the month to review it."), 409
            res = db.execute(text(
                "DELETE FROM saved_schedule_versions WHERE id=:id AND NOT COALESCE(published, FALSE)"
            ), {"id": row["id"]})
            if res.rowcount:
                db.execute(text("DELETE FROM global_config WHERE key=:key"),
                           {"key": f"schedule_exceptions_v1_{year}_{month}_{version}"})
        if res.rowcount == 0:
            return jsonify({"error": "Version not found"}), 404
        return jsonify({"ok": True})


    @app.route('/preassignments_for_month')
    @admin_required
    def preassignments_for_month():
        try:
            year = int(request.args.get('year'))
            month = int(request.args.get('month'))
        except Exception:
            return jsonify({"error": "Invalid parameters"}), 400
        db = get_db()
        # Load raw preassignments JSON for the month
        row = db.execute(text("SELECT preassignment_data FROM preassignments WHERE year = :year AND month = :month"), {"year": year, "month": month}).mappings().fetchone()
        if not row or not row['preassignment_data']:
            return jsonify({})
        try:
            raw = row['preassignment_data']
            pre = raw if isinstance(raw, dict) else json.loads(raw)
        except Exception:
            return jsonify({})
        # Map surgeon IDs to names for convenience in the UI
        surgeons = get_all_surgeons()
        id_to_name = {s['id']: s['name'] for s in surgeons}
        enriched = {}
        for day, lvls in (pre or {}).items():
            if not isinstance(lvls, dict):
                continue
            enriched.setdefault(day, {})
            for lvl, sid in lvls.items():
                try:
                    si = int(sid) if sid not in [None, ""] else None
                except Exception:
                    si = None
                if si:
                    enriched[day][lvl] = {"id": si, "name": id_to_name.get(si, str(si))}
        return jsonify(enriched)



    #############################################
    # Start, poll, cancel endpoints
    #############################################

    # --- Route to start a new solve job ---

    # --- Route to poll status of a job ---

    # --- Route to cancel a running job ---



#############################################
# Preassignment
#############################################
    @app.route('/preassignment', methods=['GET', 'POST'])
    @admin_required
    def preassignment():
        import calendar, datetime
        from helper import get_all_surgeons, parse_call_levels
        db = get_db()
        
        if request.method == 'POST':
            # Process form submission
            preassignments = {}
            # Each field is named "preassignment_<day>_<level>"
            for key, value in request.form.items():
                if key.startswith("preassignment_"):
                    parts = key.split("_")
                    # parts[1] = day (ISO date string), parts[2] = level
                    day = parts[1]
                    level = parts[2]
                    if value:
                        preassignments.setdefault(day, {})[level] = int(value)
                    else:
                        preassignments.setdefault(day, {})[level] = None

            # Save to database – if record exists update; otherwise insert.
            year = request.args.get('year', None, type=int)
            month = request.args.get('month', None, type=int)
            if not year or not month:
                today = datetime.date.today()
                year, month = today.year, today.month

            with db.begin():
                row = db.execute(
                    text("SELECT id FROM preassignments WHERE year = :year AND month = :month"),
                    {"year": year, "month": month}
                ).fetchone()
                if row:
                    row_dict = row._mapping  # Access the row as a mapping object
                    db.execute(
                        text(f"UPDATE preassignments SET preassignment_data = {json_cast('data')}, date_updated = {sql_now()} WHERE id = :id"),
                        {"data": json.dumps(preassignments), "id": row_dict["id"]}
                    )
                else:
                    db.execute(
                        text(f"INSERT INTO preassignments (year, month, preassignment_data) VALUES (:year, :month, {json_cast('data')})"),
                        {"year": year, "month": month, "data": json.dumps(preassignments)}
                    )
                flash("Preassignments updated successfully!", "success")
                return redirect(url_for('preassignment', year=year, month=month))
        else:
            # GET: load the desired year/month and build a table.
            year = request.args.get('year', None, type=int)
            month = request.args.get('month', None, type=int)
            if not year or not month:
                today = datetime.date.today()
                year, month = today.year, today.month
            days = [
                datetime.date(year, month, d).isoformat()
                for d in range(1, calendar.monthrange(year, month)[1] + 1)
            ]
            # Build candidate lists for each level similar to scheduler.py logic
            surgeons = get_all_surgeons()
            _gc_pre = get_global_config()
            _l2g1_pre = str(_gc_pre.get("enable_l2g1_primary_calls", "0")) == "1"
            candidates = {}
            for level in ["1A", "1B", "Urology", "2A", "2B", "3", "4"]:
                candidate_options = [s for s in surgeons if level in parse_call_levels(s.get("call_levels", ""))]
                if _l2g1_pre and level == "1A":
                    have = {s.get("id") for s in candidate_options}
                    for s in surgeons:
                        if get_level2_group(s) == 1 and s.get("id") is not None and s["id"] not in have:
                            candidate_options.append(s)
                            have.add(s["id"])
                candidate_options.sort(key=lambda s: s["name"])
                candidates[level] = candidate_options
            # Load any existing preassignments from the database
            row = db.execute(
                text("SELECT preassignment_data FROM preassignments WHERE year = :year AND month = :month"),
                {"year": year, "month": month}
            ).fetchone()
            if row:
                row_dict = row._mapping
                preassignments = coerce_json_column(row_dict["preassignment_data"]) or {}
            else:
                preassignments = {}
            return render_template(
                "preassignment.html",
                year=year,
                month=month,
                days=days,
                levels=["1A", "1B", "Urology", "2A", "2B", "3", "4"],
                candidates=candidates,
                preassignments=preassignments
            )
        

###############################################
# End of App
################################################

    from request_calendar import register_request_calendar
    from scheduling_workspace import register_scheduling_workspace
    import generation
    generation.register_generation(app, admin_required)
    register_request_calendar(app, is_admin_authenticated)
    register_scheduling_workspace(app, admin_required, solve_jobs)
    return app

#############################################
# Run the App
#############################################
if __name__=="__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "0") == "1"
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT",5000)), debug=debug_mode)
