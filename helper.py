import calendar
import datetime
import json
import flask
from dateutil.parser import parse
from flask import g, request, has_app_context
import os
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Supabase Postgres connection URL (from your .env)
DATABASE_URL = os.getenv('DATABASE_URL')
if not DATABASE_URL:
    raise RuntimeError("Missing DATABASE_URL environment variable")

# Create a SQLAlchemy engine
ENGINE = create_engine(DATABASE_URL, pool_pre_ping=True)

#############################################
# Database Setup and Utility Functions
#############################################

def get_db() -> Connection:
    """
    Returns a SQLAlchemy Connection bound to the Supabase Postgres database.
    """
    if '_db' not in g:
        g._db = ENGINE.connect()
    return g._db

def json_cast(param_name):
    """
    Returns the SQL fragment for inserting a JSON parameter.
    Postgres requires CAST(:param AS JSONB), while SQLite expects just :param (TEXT).
    """
    db = get_db()
    if db.dialect.name == 'sqlite':
        return f":{param_name}"
    else:
        return f"CAST(:{param_name} AS JSONB)"

def sql_now():
    """
    Returns the SQL function for current timestamp.
    Postgres: now()
    SQLite: CURRENT_TIMESTAMP
    """
    db = get_db()
    if db.dialect.name == 'sqlite':
        return "CURRENT_TIMESTAMP"
    else:
        return "now()"

def sql_true():
    """
    Returns the SQL literal for TRUE.
    Postgres: TRUE
    SQLite: 1
    """
    db = get_db()
    if db.dialect.name == 'sqlite':
        return "1"
    else:
        return "TRUE"

def sql_false():
    """
    Returns the SQL literal for FALSE.
    Postgres: FALSE
    SQLite: 0
    """
    db = get_db()
    if db.dialect.name == 'sqlite':
        return "0"
    else:
        return "FALSE"

def close_db(error=None):
    """
    Closes the SQLAlchemy Connection at the end of the request.
    """
    conn = g.pop('_db', None)
    if conn is not None:
        conn.close()



def init_generation_tables(db):
    """Install only the private generation queue and notification list, atomically."""
    postgres = db.dialect.name == 'postgresql'
    if postgres:
        # Concurrent cold starts must not race to create the same tables.
        db.execute(text("SELECT pg_advisory_xact_lock(167405, 1)"))
    db.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS generation_jobs (
            id TEXT PRIMARY KEY,
            year INTEGER NOT NULL,
            month INTEGER NOT NULL,
            seconds INTEGER NOT NULL,
            status TEXT NOT NULL,
            submitted BIGINT NOT NULL,
            started BIGINT,
            finished BIGINT,
            heartbeat BIGINT,
            owner TEXT,
            stage TEXT,
            inputs TEXT,
            version_id INTEGER,
            result TEXT,
            error TEXT,
            notification TEXT
        )
    """)
    db.exec_driver_sql("""
        CREATE INDEX IF NOT EXISTS generation_jobs_history
        ON generation_jobs (submitted DESC, id DESC)
    """)
    db.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS generation_recipients (
            email TEXT PRIMARY KEY
        )
    """)
    if postgres:
        # Supabase exposes public-schema tables to the Data API by default.
        for table in ('generation_jobs', 'generation_recipients'):
            db.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def init_team_duty_tables(db):
    """Install the private duty roster table on an existing scheduler database."""
    postgres = db.dialect.name == "postgresql"
    if postgres:
        exists = text("SELECT to_regclass('team_duty_rosters') IS NOT NULL")
        if db.execute(exists).scalar_one():
            return
        db.execute(text("SELECT pg_advisory_xact_lock(167405, 2)"))
        if db.execute(exists).scalar_one():
            return
    data_type = "JSONB" if postgres else "TEXT"
    db.exec_driver_sql(f"""
        CREATE TABLE IF NOT EXISTS team_duty_rosters (
            team INTEGER PRIMARY KEY,
            revision INTEGER NOT NULL,
            roster_data {data_type} NOT NULL
        )
    """)
    if postgres:
        db.exec_driver_sql("ALTER TABLE team_duty_rosters ENABLE ROW LEVEL SECURITY")


def ensure_unique_availability(db):
    """Upgrade legacy request rows once, keeping any removed automatic no-call."""
    index = "uq_availability_surgeon_date_type"
    if db.dialect.name == "postgresql":
        def installed():
            return db.execute(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": index}).scalar_one()

        if installed():
            return
        # Older revisions also lock the surgeon before editing override keys.
        db.exec_driver_sql("LOCK TABLE surgeons IN EXCLUSIVE MODE")
        db.exec_driver_sql("LOCK TABLE surgeon_availability IN SHARE ROW EXCLUSIVE MODE")
        if installed():
            return
    else:
        exists = text("SELECT 1 FROM sqlite_master WHERE type='index' AND name=:name")
        if db.execute(exists, {"name": index}).scalar():
            return
        # Python's SQLite driver can defer BEGIN until the first write.
        if not db.connection.driver_connection.in_transaction:
            db.exec_driver_sql("BEGIN IMMEDIATE")
        if db.execute(exists, {"name": index}).scalar():
            return

    duplicates = db.execute(text("""
        SELECT id FROM (
            SELECT a.id, ROW_NUMBER() OVER (
                PARTITION BY a.surgeon_id, a.date, a.request_type
                ORDER BY CASE WHEN c.key IS NULL THEN 1 ELSE 0 END, a.id
            ) AS copy_number
            FROM surgeon_availability a LEFT JOIN global_config c
              ON c.key = :prefix || CAST(a.id AS TEXT)
            WHERE a.surgeon_id IS NOT NULL AND a.date IS NOT NULL AND a.request_type IS NOT NULL
        ) ranked WHERE copy_number > 1
    """), {"prefix": AUTO_NO_CALL_REMOVED}).scalars().all()
    if duplicates:
        db.execute(text("DELETE FROM global_config WHERE key=:key"),
                   [{"key": AUTO_NO_CALL_REMOVED + str(row_id)} for row_id in duplicates])
        db.execute(text("DELETE FROM surgeon_availability WHERE id=:id"),
                   [{"id": row_id} for row_id in duplicates])
    db.exec_driver_sql(f"CREATE UNIQUE INDEX {index} ON surgeon_availability (surgeon_id, date, request_type)")


def init_db():
    db = get_db()
    is_sqlite = db.dialect.name == 'sqlite'

    # Use a transaction context manager
    with db.begin():
        # ── 1) Create all tables if they don't exist ──

        ddl_statements = [
            """
            CREATE TABLE IF NOT EXISTS surgeons (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                call_levels TEXT NOT NULL,
                nlth BOOLEAN NOT NULL DEFAULT FALSE,
                team TEXT NOT NULL,
                manual_less_calls_credit INTEGER NOT NULL DEFAULT 0,
                manual_more_calls_credit INTEGER NOT NULL DEFAULT 0
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS saved_schedule (
                id SERIAL PRIMARY KEY,
                year INTEGER,
                month INTEGER,
                schedule_data JSONB,
                date_saved TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
                UNIQUE (year, month)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS max_calls_config (
                level_group TEXT PRIMARY KEY,
                max_calls INTEGER
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS surgeon_availability (
                id SERIAL PRIMARY KEY,
                surgeon_id INTEGER REFERENCES surgeons(id),
                request_type TEXT,
                date DATE
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS global_config (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            """,
            # New table: one row per (team, weekday)
            """
            CREATE TABLE IF NOT EXISTS team_day_preferences (
                team TEXT NOT NULL,
                weekday INTEGER NOT NULL,
                preference INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (team, weekday)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS preassignments (
                id SERIAL PRIMARY KEY,
                year INTEGER,
                month INTEGER,
                preassignment_data JSONB,
                date_updated TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
                UNIQUE (year, month)
            );
            """
            ,
            # Stores prior-month last two day assignments per current (year, month)
            """
            CREATE TABLE IF NOT EXISTS prior_last_two (
                id SERIAL PRIMARY KEY,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                m2 JSONB,
                m1 JSONB,
                updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
                UNIQUE (year, month)
            );
            """
            ,
            # Versioned saved schedules
            """
            CREATE TABLE IF NOT EXISTS saved_schedule_versions (
                id SERIAL PRIMARY KEY,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                version INTEGER NOT NULL,
                version_name TEXT NOT NULL DEFAULT '',
                schedule_data JSONB NOT NULL,
                published BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
                UNIQUE (year, month, version)
            );
            """
            ,
            # Stores which surgeon is the NLTH surgeon for a given (year, month)
            """
            CREATE TABLE IF NOT EXISTS monthly_nlth (
                id SERIAL PRIMARY KEY,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                surgeon_id INTEGER,
                UNIQUE (year, month)
            );
            """
        ]
        
        for ddl in ddl_statements:
            if is_sqlite:
                # Basic replacements for SQLite compatibility
                ddl = ddl.replace("SERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
                ddl = ddl.replace("JSONB", "TEXT")
                ddl = ddl.replace("TIMESTAMP WITHOUT TIME ZONE DEFAULT now()", "DATETIME DEFAULT CURRENT_TIMESTAMP")
                ddl = ddl.replace("BOOLEAN", "INTEGER") # SQLite uses 0/1
                ddl = ddl.replace("TRUE", "1").replace("FALSE", "0")
            
            # exec_driver_sql allows raw SQL strings
            db.exec_driver_sql(ddl)

        init_generation_tables(db)
        init_team_duty_tables(db)
        ensure_unique_availability(db)

        # ── 1b) Ensure surgeons table has required columns/constraints ──
        # Add columns if they are missing
        if is_sqlite:
            # SQLite ADD COLUMN support is good, but IF NOT EXISTS is syntax dependent.
            # safe to catch error if column exists
            try:
                db.exec_driver_sql("ALTER TABLE surgeons ADD COLUMN nlth INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                db.exec_driver_sql("ALTER TABLE surgeons ADD COLUMN team TEXT DEFAULT ''")
            except Exception:
                pass
            try:
                db.exec_driver_sql("ALTER TABLE surgeons ADD COLUMN manual_less_calls_credit INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                db.exec_driver_sql("ALTER TABLE surgeons ADD COLUMN manual_more_calls_credit INTEGER DEFAULT 0")
            except Exception:
                pass
        else:
            db.exec_driver_sql(
                """
                ALTER TABLE surgeons
                ADD COLUMN IF NOT EXISTS nlth BOOLEAN DEFAULT FALSE
                """
            )
            db.exec_driver_sql(
                """
                ALTER TABLE surgeons
                ADD COLUMN IF NOT EXISTS team TEXT DEFAULT ''
                """
            )
            db.exec_driver_sql(
                """
                ALTER TABLE surgeons
                ADD COLUMN IF NOT EXISTS manual_less_calls_credit INTEGER DEFAULT 0
                """
            )
            db.exec_driver_sql(
                """
                ALTER TABLE surgeons
                ADD COLUMN IF NOT EXISTS manual_more_calls_credit INTEGER DEFAULT 0
                """
            )
            db.exec_driver_sql(
                """
                ALTER TABLE saved_schedule_versions
                ADD COLUMN IF NOT EXISTS version_name TEXT DEFAULT ''
                """
            )

        # Backfill NULLs, then enforce NOT NULL
        false_val = "0" if is_sqlite else "FALSE"
        db.exec_driver_sql(f"UPDATE surgeons SET nlth = {false_val} WHERE nlth IS NULL")
        db.exec_driver_sql("UPDATE surgeons SET team = '' WHERE team IS NULL")
        db.exec_driver_sql("UPDATE surgeons SET manual_less_calls_credit = 0 WHERE manual_less_calls_credit IS NULL")
        db.exec_driver_sql("UPDATE surgeons SET manual_more_calls_credit = 0 WHERE manual_more_calls_credit IS NULL")
        # Add version_name only when missing (avoid raising in-transaction errors).
        has_version_name = False
        if is_sqlite:
            cols = db.exec_driver_sql("PRAGMA table_info(saved_schedule_versions)").fetchall()
            has_version_name = any((c[1] == "version_name") for c in cols)
        else:
            row = db.execute(
                text(
                    """
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_name = 'saved_schedule_versions'
                      AND column_name = 'version_name'
                    LIMIT 1
                    """
                )
            ).fetchone()
            has_version_name = bool(row)
        if not has_version_name:
            db.exec_driver_sql("ALTER TABLE saved_schedule_versions ADD COLUMN version_name TEXT DEFAULT ''")
        db.exec_driver_sql("UPDATE saved_schedule_versions SET version_name = '' WHERE version_name IS NULL")
        db.exec_driver_sql("UPDATE saved_schedule_versions SET version_name = 'v' || version WHERE version_name = ''")
        
        if not is_sqlite:
            db.exec_driver_sql("ALTER TABLE surgeons ALTER COLUMN nlth SET NOT NULL")
            db.exec_driver_sql("ALTER TABLE surgeons ALTER COLUMN team SET NOT NULL")
            db.exec_driver_sql("ALTER TABLE surgeons ALTER COLUMN manual_less_calls_credit SET NOT NULL")
            db.exec_driver_sql("ALTER TABLE surgeons ALTER COLUMN manual_more_calls_credit SET NOT NULL")


        # ── 2) Seed global_config defaults ──
        defaults = {
            "no_call_hard":          "1",
            "fairness_weight":       "1000",
            "fairness_fallback_policy": "auto_relax",
            "gamma_no_call":         "10",
            "gamma_unavail_prev":    "5",
            "gamma_1B":              "1",
            "gamma_balance":         "100",
            "gamma_spacing":         "10",
            "spacing_threshold":     "7",
            "gamma_weekend_balance": "50",
            "gamma_consec_weekend":  "20",
            "gamma_urology_weekend": "50",
            "enable_urology_weekend_penalty": "1",
            "gamma_team_pref":       "10",
            "enable_two_pass_fairness_priority": "1",
            "enable_deviation_sum": "1",
            "enable_l2g1_primary_calls": "0",
            "enable_l2g1_primary_2a_same_day_penalty": "1",
            "gamma_l2g1_primary_2a_same_day": "30",
        }
        
        insert_gc = text("""
            INSERT INTO global_config (key, value)
            VALUES (:key, :value)
            ON CONFLICT (key) DO NOTHING
        """)
        for key, val in defaults.items():
            db.execute(insert_gc, {"key": key, "value": val})

        # ── 3) Seed max_calls_config defaults ──
        max_defaults = {"1": 10, "2": 10, "3": 10, "4": 10, "l2g1_1ab": 4, "l2g1_1a": 4, "l2g1_1a_total": 8, "urology_min": 2, "urology_max": 6, "level34_max_3": 10, "level34_max_4": 10, "l2g4_max_2b": 1, "l2g4_max_3": 10}
        insert_mc = text("""
            INSERT INTO max_calls_config (level_group, max_calls)
            VALUES (:group, :max_calls)
            ON CONFLICT (level_group) DO NOTHING
        """)
        for group, max_val in max_defaults.items():
            db.execute(insert_mc, {"group": group, "max_calls": max_val})

        # Seed one row per team per weekday with default preference=0
        teams = ['Team 1', 'Team 2', 'Team 3', 'Team 4', 'Urology']
        insert_pref = text("""
        INSERT INTO team_day_preferences (team, weekday, preference)
        VALUES (:team, :weekday, 0)
        ON CONFLICT (team, weekday) DO NOTHING
        """)

        for team in teams:
            for weekday in range(7):
                db.execute(insert_pref, {"team": team, "weekday": weekday})

        # Transaction will be automatically committed when exiting the context

def group_dates(date_list):
    """
    Given a sorted list of ISO date strings, group consecutive dates into ranges.
    Returns a list of dictionaries with keys 'start' and 'end'.
    """
    if not date_list:
        return []
    # Convert the date strings to date objects.
    # Normalize everything to date objects
    date_objs = []
    for d in date_list:
        if isinstance(d, datetime.date):
            date_objs.append(d)
        elif isinstance(d, str):
            # Fastest way to parse YYYY-MM-DD
            date_objs.append(datetime.date.fromisoformat(d))
        else:
            raise TypeError(f"Unsupported type in date_list: {type(d)}")
    date_objs.sort()
    
    groups = []
    start = date_objs[0]
    end = date_objs[0]
    for d in date_objs[1:]:
        if d == end + datetime.timedelta(days=1):
            end = d
        else:
            groups.append({"start": start.isoformat(), "end": end.isoformat()})
            start = d
            end = d
    groups.append({"start": start.isoformat(), "end": end.isoformat()})
    return groups

def parse_call_levels(call_levels):
    if isinstance(call_levels, (list, tuple)):
        return [str(l).strip() for l in call_levels if str(l).strip()]
    if not call_levels:
        return []
    s = str(call_levels).strip().strip('"').strip("'")
    return [lvl.strip().strip('"').strip("'") for lvl in s.split(',') if lvl.strip()]


def get_level2_group(surgeon):
    """
    Level-2 grouping:
      1 → 2A only
      2 → 2A + 2B
      3 → 2B only
    """
    cl       = parse_call_levels(surgeon.get("call_levels",""))
    has_2A   = "2A" in cl
    has_2B   = "2B" in cl
    has_3    = "3" in cl

    # 1A-only surgeons who still need supervision
    if has_2A and not has_2B:
        return 1

    # 2A-only surgeons who do NOT need supervision
    if has_2A and has_2B:
        return 2

    # Supervisors (can do both 2A and 2B)
    if not has_2A and has_2B and not has_3:
        return 3

    # 3rd calls who are also supervisors
    if not has_2A and has_2B and has_3:
        return 4
    
    return None


def get_level34_subgroup_ids(surgeons):
    """Surgeon IDs with both level 3 and level 4."""
    return {
        int(s["id"])
        for s in surgeons
        if s.get("id") is not None
        and "3" in parse_call_levels(s.get("call_levels", ""))
        and "4" in parse_call_levels(s.get("call_levels", ""))
    }


def g3_balance_count_for_sid(sid, counts_by_level, group4_l2_ids):
    if "_actual_call_days" in counts_by_level:
        return int(counts_by_level["_actual_call_days"])
    total = counts_by_level.get("3", 0)
    if sid in group4_l2_ids:
        total += counts_by_level.get("2B", 0)
    return total


def g4_balance_count_for_sid(sid, counts_by_level, level34_ids):
    if "_actual_call_days" in counts_by_level:
        return int(counts_by_level["_actual_call_days"])
    total = counts_by_level.get("4", 0)
    if sid in level34_ids:
        total += counts_by_level.get("3", 0)
    return total


def accumulate_name_schedule_counts(schedule, surgeons):
    """
    Count per-surgeon level assignments from a day -> {level: surgeon name} schedule.
    Returns role counts plus ``_actual_call_days`` and separate Level-1 day counts.
    Role counts remain available for role-specific caps; fairness uses actual days.
    """
    import datetime as _dt

    levels = ["1A", "1B", "Urology", "2A", "2B", "3", "4"]
    id_by_name = {
        str(s.get("name") or "").strip(): int(s["id"])
        for s in surgeons
        if s.get("name") and s.get("id") is not None
    }
    counts_by_sid = {
        int(s["id"]): {**{L: 0 for L in levels}, "_actual_call_days": 0}
        for s in surgeons
        if s.get("id") is not None
    }
    level1_days_by_sid = {
        int(s["id"]): 0 for s in surgeons if s.get("id") is not None
    }

    def resolve_sid(value):
        if value in (None, "", -1):
            return None
        name = str(value).strip()
        if name in id_by_name:
            return id_by_name[name]
        try:
            sid = int(value)
        except (TypeError, ValueError):
            return None
        return sid if sid in counts_by_sid else None

    for day, assigns in (schedule or {}).items():
        if not isinstance(assigns, dict):
            continue
        try:
            _dt.date.fromisoformat(str(day))
        except Exception:
            continue
        assigned_today = set()
        for L in levels:
            sid = resolve_sid(assigns.get(L))
            if sid is None or sid not in counts_by_sid:
                continue
            counts_by_sid[sid][L] += 1
            assigned_today.add(sid)
        for sid in assigned_today:
            counts_by_sid[sid]["_actual_call_days"] += 1
        lvl1_sids_today = set()
        for L in ("1A", "1B"):
            sid = resolve_sid(assigns.get(L))
            if sid is not None and sid in level1_days_by_sid:
                lvl1_sids_today.add(sid)
        for sid in lvl1_sids_today:
            level1_days_by_sid[sid] += 1

    return counts_by_sid, level1_days_by_sid


def cohort_balance_count_for_sid(key, sid, counts_by_sid, level1_days_by_sid, group4_l2_ids, level34_ids):
    """Count actual call days for a cohort member, retaining old-count compatibility."""
    if "_actual_call_days" in counts_by_sid.get(sid, {}):
        return int(counts_by_sid[sid]["_actual_call_days"])
    if key == "g1":
        return int(level1_days_by_sid.get(sid, 0))
    if key == "g2":
        level_counts = counts_by_sid.get(sid, {})
        return int(level_counts.get("1A", 0) + level_counts.get("2A", 0) + level_counts.get("2B", 0))
    if key == "g3":
        return int(g3_balance_count_for_sid(sid, counts_by_sid.get(sid, {}), group4_l2_ids))
    if key == "g4":
        return int(g4_balance_count_for_sid(sid, counts_by_sid.get(sid, {}), level34_ids))
    return 0


def build_cohort_horizon_display(year: int, month: int, schedule=None, surgeons: list | None = None):
    """
    Historical half-year totals plus optional current schedule, for retrospective statistics.
    Scheduling uses build_monthly_cohort_display; these totals never set monthly targets.
    """
    if surgeons is None:
        surgeons = get_all_surgeons()

    prior_summary = build_half_year_cohort_summary(year, month, surgeons=surgeons)
    prior_by_key = {
        g["key"]: {m["surgeon_id"]: int(m["count"]) for m in g["members"]}
        for g in prior_summary["groups"]
    }

    month_by_key = {g["key"]: {} for g in prior_summary["groups"]}
    if schedule:
        counts_by_sid, level1_days_by_sid = accumulate_name_schedule_counts(schedule, surgeons)
        group4_l2_ids = {
            int(s["id"])
            for s in surgeons
            if s.get("id") is not None and get_level2_group(s) == 4
        }
        level34_ids = get_level34_subgroup_ids(surgeons)
        for g in prior_summary["groups"]:
            key = g["key"]
            for m in g["members"]:
                sid = m["surgeon_id"]
                month_by_key[key][sid] = cohort_balance_count_for_sid(
                    key, sid, counts_by_sid, level1_days_by_sid, group4_l2_ids, level34_ids
                )

    def _member_rows(group_key, member_filter=None):
        src = next(g for g in prior_summary["groups"] if g["key"] == group_key)
        rows = []
        for m in src["members"]:
            sid = m["surgeon_id"]
            surgeon_obj = next((s for s in surgeons if int(s.get("id", -1)) == sid), None)
            if surgeon_obj and surgeon_obj.get("nlth"):
                continue
            if member_filter is not None and not member_filter(surgeon_obj):
                continue
            prior = int(prior_by_key.get(group_key, {}).get(sid, 0))
            month_cnt = int(month_by_key.get(group_key, {}).get(sid, 0))
            rows.append(
                {
                    "surgeon_id": sid,
                    "name": m["name"],
                    "prior": prior,
                    "month": month_cnt,
                    "this_month": month_cnt,
                    "horizon": prior + month_cnt,
                }
            )
        rows.sort(key=lambda r: (r["name"] or "").lower())
        return rows

    def _l2_group(surgeon_obj, n):
        return surgeon_obj is not None and get_level2_group(surgeon_obj) == n

    cards = [
        {"key": "g1", "label": "Group 1 (1A+1B)", "members": _member_rows("g1")},
        {
            "key": "g2",
            "label": "Group 2 (2A+2B)",
            "sections": [
                {
                    "key": "g2_supervised",
                    "label": "2A-only surgeons",
                    "members": _member_rows("g2", lambda s: _l2_group(s, 1)),
                },
                {
                    "key": "g2_supervisors",
                    "label": "2B surgeons (including 2A+2B-qualified)",
                    "members": _member_rows("g2", lambda s: _l2_group(s, 2) or _l2_group(s, 3)),
                },
            ],
        },
        {"key": "g3", "label": "Group 3 (3 +2B grp4)", "members": _member_rows("g3")},
        {"key": "g4", "label": "Group 4 (4 +3 if 3+4)", "members": _member_rows("g4")},
    ]

    return {
        "year": year,
        "month": month,
        "period": "historical_half_year",
        "window_start_month": prior_summary.get("window_start_month"),
        "months_included": prior_summary.get("months_included") or [],
        "cards": cards,
    }


def get_year_month():
    """
    Reads 'year' and 'month' from query parameters. If not provided,
    defaults to today's year and month.
    """
    try:
        year_val = int(request.args.get('year', datetime.date.today().year))
        month_val = int(request.args.get('month', datetime.date.today().month))
    except ValueError:
        year_val = datetime.date.today().year
        month_val = datetime.date.today().month
    return year_val, month_val

#############################################
# Team preferences by day
#############################################

def get_team_day_prefs():
    db = get_db()
    result = db.execute(
        text("SELECT team, weekday, preference FROM team_day_preferences")
    )
    rows = result.mappings().all()
    # build { team: { weekday: preference, … }, … }
    prefs = {}
    for row in rows:
        team = row['team']
        wd   = row['weekday']
        pref = row['preference']
        prefs.setdefault(team, {})[wd] = pref
    return prefs

def update_team_day_prefs(new_prefs):
    db = get_db()
    stmt = text(
        """
        INSERT INTO team_day_preferences (team, weekday, preference)
        VALUES (:team, :weekday, :preference)
        ON CONFLICT (team, weekday) DO UPDATE
        SET preference = EXCLUDED.preference
        """
    )
    # Reuse an already-open request transaction (autobegin) when present.
    if db.in_transaction():
        for team, by_wd in new_prefs.items():
            for wd, pref in by_wd.items():
                db.execute(stmt, {
                    "preference": pref,
                    "team":       team,
                    "weekday":    wd
                })
        return
    with db.begin():
        for team, by_wd in new_prefs.items():
            for wd, pref in by_wd.items():
                db.execute(stmt, {
                    "preference": pref,
                    "team":       team,
                    "weekday":    wd
                })

#############################################
# Global Config for No Call Request Handling
#############################################

# Keep an override against the original leave row. Re-entering deleted leave
# creates a new row and therefore a new automatic no-call.
AUTO_NO_CALL_REMOVED = "auto-no-call-removed:"


def get_raw_global_config():
    """Read stored values without applying policy defaults or writing to the database."""
    db = get_db()
    result = db.execute(text("SELECT key, value FROM global_config WHERE key NOT LIKE :removed"),
                        {"removed": AUTO_NO_CALL_REMOVED + "%"})
    rows = result.fetchall()
    return {row._mapping['key']: row._mapping['value'] for row in rows}


def get_global_config():
    """Return the effective monthly policy while preserving the stored configuration."""
    from scheduling_rules import get_effective_config
    return get_effective_config(get_raw_global_config())


def update_global_config(new_config):
    db = get_db()
    upsert_stmt = text(
        """
        INSERT INTO global_config (key, value)
        VALUES (:key, :value)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """
    )
    # Reuse an already-open request transaction (autobegin) when present.
    if db.in_transaction():
        for key, value in new_config.items():
            db.execute(upsert_stmt, {"key": key, "value": str(value)})
        return
    with db.begin():
        for key, value in new_config.items():
            db.execute(upsert_stmt, {"key": key, "value": str(value)})

def get_next_month_unavail_deadline(now: datetime.datetime | None = None):
    """
    Returns a datetime representing the configured deadline for submitting
    unavailability requests for the next month. If the deadline feature
    is disabled or misconfigured, returns None.
    The deadline is defined as an absolute datetime in the current month
    (the month preceding the upcoming schedule month).
    """
    cfg = get_global_config()
    if str(cfg.get("enable_unavail_deadline", "0")) == "0":
        return None
    if now is None:
        now = datetime.datetime.now()
    try:
        deadline_day = int(cfg.get("unavail_deadline_day", "20"))
    except Exception:
        deadline_day = 20
    time_str = cfg.get("unavail_deadline_time", "23:59")
    try:
        hour, minute = [int(part) for part in time_str.split(":")[:2]]
    except Exception:
        hour, minute = 23, 59
    # clamp components
    hour = max(0, min(23, hour))
    minute = max(0, min(59, minute))
    year = now.year
    month = now.month
    # Ensure day exists within this month
    max_day = calendar.monthrange(year, month)[1]
    day = max(1, min(max_day, deadline_day))
    try:
        return datetime.datetime(year, month, day, hour, minute)
    except ValueError:
        # fallback to end of month
        return datetime.datetime(year, month, max_day, hour, minute)

def is_unavail_deadline_passed(now: datetime.datetime | None = None):
    """
    Helper returning (deadline_datetime, passed_bool). Deadline is None and passed False
    when feature disabled.
    """
    deadline_dt = get_next_month_unavail_deadline(now=now)
    if deadline_dt is None:
        return None, False
    if now is None:
        now = datetime.datetime.now()
    return deadline_dt, now >= deadline_dt

def get_all_surgeons():
    db = get_db()
    result = db.execute(text("SELECT * FROM surgeons"))
    rows = result.mappings().all()      # ← get list of dicts
    surgeons = [dict(r) for r in rows]
    for surgeon in surgeons:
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
        # UI semantics: negative = fewer calls, positive = more calls
        surgeon["manual_call_credit"] = more_credit - less_credit
    return surgeons


def update_surgeon_manual_call_credits(credits_by_surgeon_id: dict):
    """
    Persist per-surgeon manual call-credit preferences.
    credits_by_surgeon_id format:
      {
        12: {"less_calls_credit": 2, "more_calls_credit": 0},
        15: {"less_calls_credit": 0, "more_calls_credit": 1},
      }
    """
    db = get_db()
    stmt = text(
        """
        UPDATE surgeons
        SET manual_less_calls_credit = :less_credit,
            manual_more_calls_credit = :more_credit
        WHERE id = :sid
        """
    )
    with db.begin():
        for sid_raw, values in (credits_by_surgeon_id or {}).items():
            try:
                sid = int(sid_raw)
            except Exception:
                continue
            values = values or {}
            try:
                less_credit = int(values.get("less_calls_credit", 0))
            except Exception:
                less_credit = 0
            try:
                more_credit = int(values.get("more_calls_credit", 0))
            except Exception:
                more_credit = 0
            less_credit = max(0, less_credit)
            more_credit = max(0, more_credit)
            db.execute(
                stmt,
                {
                    "sid": sid,
                    "less_credit": less_credit,
                    "more_credit": more_credit,
                },
            )

def get_max_calls_config():
    db = get_db()
    result = db.execute(text("SELECT level_group, max_calls FROM max_calls_config"))
    rows = result.fetchall()
    return {row._mapping['level_group']: row._mapping['max_calls'] for row in rows}

def update_max_calls_config(new_config, *, balance_group=None):
    db = get_db()
    upsert_stmt = text(
        """
        INSERT INTO max_calls_config (level_group, max_calls)
        VALUES (:group, :max_val)
        ON CONFLICT (level_group) DO UPDATE SET max_calls = EXCLUDED.max_calls
        """
    )
    with db.begin():
        for group, max_val in new_config.items():
            db.execute(upsert_stmt, {"group": group, "max_val": max_val})
        if balance_group is not None:
            update_global_config({"l2g4_balance_group": balance_group})

def remove_automatic_no_call(db, surgeon_id, source_date, source_type):
    """Only an existing leave request can have its own automatic day removed."""
    return db.execute(text(
        "INSERT INTO global_config (key, value) "
        "SELECT :prefix || CAST(id AS TEXT), '1' FROM surgeon_availability "
        "WHERE surgeon_id=:sid AND date=:day AND request_type=:kind "
        "ON CONFLICT (key) DO NOTHING"
    ), {"prefix": AUTO_NO_CALL_REMOVED, "sid": surgeon_id, "day": source_date,
        "kind": source_type}).rowcount


def delete_availability_requests(db, surgeon_id, *, kind=None, start=None, end=None):
    """Delete a request range or all of a departing surgeon's requests and overrides."""
    where = "surgeon_id=:sid"
    params = {"sid": surgeon_id}
    if kind is not None:
        where += " AND request_type=:kind AND date BETWEEN :start AND :end"
        params.update(kind=kind, start=start, end=end)
    db.execute(text(
        "DELETE FROM global_config WHERE key IN ("
        "SELECT :prefix || CAST(id AS TEXT) FROM surgeon_availability WHERE " + where + ")"
    ), {**params, "prefix": AUTO_NO_CALL_REMOVED})
    return db.execute(text("DELETE FROM surgeon_availability WHERE " + where), params).rowcount


def availability_rows(db, *, surgeon_id=None, window=None):
    """Read one snapshot for the displayed month and/or a surgeon's complete editor."""
    query = (
        "SELECT a.id, a.surgeon_id, a.request_type, a.date, c.key IS NOT NULL AS skip_pre_leave_no_call "
        "FROM surgeon_availability a LEFT JOIN global_config c "
        "ON c.key = :prefix || CAST(a.id AS TEXT)"
    )
    params = {"prefix": AUTO_NO_CALL_REMOVED}
    conditions = []
    if surgeon_id is not None:
        conditions.append("a.surgeon_id=:sid")
        params["sid"] = surgeon_id
    if window is not None:
        # A leave on the exclusive end date can affect the last day in view.
        conditions.append("a.date BETWEEN :start AND :end")
        params.update(start=window[0], end=window[1])
    if conditions:
        query += " WHERE " + " OR ".join(conditions)
    return db.execute(text(query + " ORDER BY a.id"), params).mappings().all()


def availability_from_rows(rows, include_derived=True):
    requests = {}
    for mapping in rows:
        sid = int(mapping['surgeon_id'])
        item = {'date': mapping['date'], 'request_type': mapping['request_type']}
        if mapping.get('skip_pre_leave_no_call'):
            item['skip_pre_leave_no_call'] = True
        requests.setdefault(sid, []).append(item)
    if include_derived:
        from scheduling_rules import derive_no_call_requests
        return derive_no_call_requests(requests)
    return requests


def get_availability_requests(include_derived=True, *, surgeon_id=None):
    return availability_from_rows(availability_rows(get_db(), surgeon_id=surgeon_id), include_derived)


BLOCKING_REQUEST_TYPES = ("unavailable", "study_leave", "no_call")


def get_g1_g4_cohorts(surgeons: list | None = None):
    """Return broad eligibility cohorts for the availability overview (NLTH excluded)."""
    from scheduling_rules import cohort_memberships
    if surgeons is None:
        surgeons = get_all_surgeons()
    labels = {
        "G1": "G1 (primary calls)",
        "G2": "G2 (Level-2 calls, including exceptional 1A)",
        "G3": "G3 (level 3 and 2B+3)",
        "G4": "G4 (level 4 and 3+4)",
    }
    memberships = cohort_memberships(surgeons)
    return [
        {
            "key": key.lower(),
            "label": labels[key],
            "members": [
                {"id": int(member["id"]), "name": str(member.get("name", ""))}
                for member in sorted(memberships.get(key, []), key=lambda s: str(s.get("name", "")).lower())
            ],
        }
        for key in labels
    ]


def build_monthly_cohort_display(year: int, month: int, schedule=None, surgeons=None,
                                  availability=None, config=None):
    """Raw and credit-adjusted current-month fairness; no historical carry-over."""
    from scheduling_rules import fairness_summary
    if surgeons is None:
        surgeons = apply_monthly_nlth(get_all_surgeons(), year, month)
    if availability is None:
        availability = get_availability_requests()
    if config is None:
        config = get_global_config()
    days = [datetime.date(year, month, d).isoformat()
            for d in range(1, calendar.monthrange(year, month)[1] + 1)]
    groups = fairness_summary(schedule or {}, surgeons, days, availability=availability, config=config)
    cards = []
    for group in groups:
        key = str(group.get("id", group.get("key", ""))).lower()
        members = []
        for member in group.get("members", []):
            row = dict(member)
            raw = int(row.get("raw", row.get("calls", 0)))
            row.setdefault("surgeon_id", row.get("id"))
            row.update({"prior": 0, "month": raw, "this_month": raw, "horizon": raw})
            members.append(row)
        cards.append({**group, "key": key, "label": group.get("name", key.upper()), "members": members})
    return {"year": year, "month": month, "period": "monthly", "months_included": [],
            "groups": groups, "cards": cards}


def build_cohort_availability_calendar(start_date: datetime.date, end_date: datetime.date,
                                      surgeons: list | None = None, *, availability=None):
    """
    Build day-level availability by G1/G2/G3/G4 cohorts for [start_date, end_date).
    """
    if not isinstance(start_date, datetime.date) or not isinstance(end_date, datetime.date):
        raise TypeError("start_date and end_date must be date objects")
    if end_date <= start_date:
        raise ValueError("end_date must be after start_date")

    if surgeons is None:
        surgeons = get_all_surgeons()
    cohorts = get_g1_g4_cohorts(surgeons=surgeons)
    if availability is None:
        availability = get_availability_requests()

    blocked_by_sid = {}
    for surgeon in surgeons:
        sid = surgeon.get("id")
        if sid is None:
            continue
        sid = int(sid)
        blocked_dates = set()
        for req in availability.get(sid, []):
            if req.get("request_type") not in BLOCKING_REQUEST_TYPES:
                continue
            raw = req.get("date")
            req_date = raw if isinstance(raw, datetime.date) else None
            if req_date is None:
                try:
                    req_date = datetime.date.fromisoformat(str(raw))
                except Exception:
                    continue
            if start_date <= req_date < end_date:
                blocked_dates.add(req_date)
        blocked_by_sid[sid] = blocked_dates

    days_payload = {}
    cursor = start_date
    while cursor < end_date:
        day_key = cursor.isoformat()
        day_result = {}
        for cohort in cohorts:
            available_names = []
            available_ids = []
            unavailable_names = []
            for member in cohort["members"]:
                sid = member["id"]
                name = member["name"]
                if cursor in blocked_by_sid.get(sid, set()):
                    unavailable_names.append(name)
                else:
                    available_names.append(name)
                    available_ids.append(sid)
            day_result[cohort["key"]] = {
                "total_count": len(cohort["members"]),
                "available_count": len(available_names),
                "unavailable_count": len(unavailable_names),
                "available_names": available_names,
                "available_ids": available_ids,
                "unavailable_names": unavailable_names,
            }
        days_payload[day_key] = day_result
        cursor += datetime.timedelta(days=1)

    return {
        "cohorts": [
            {
                "key": cohort["key"],
                "label": cohort["label"],
                "total_count": len(cohort["members"]),
                "members": cohort["members"],
            }
            for cohort in cohorts
        ],
        "days": days_payload,
    }


def compute_unavailability_credit_by_surgeon(surgeons, availability, days, unavail_credit_days):
    """
    Returns {surgeon_id: credit_calls} where credit_calls is derived only from
    unavailable/study_leave days in the current solve window.
    """
    try:
        window = int(unavail_credit_days)
    except Exception:
        window = 7
    if window < 1:
        window = 7

    day_set = set(days or [])
    credits = {s['id']: 0 for s in (surgeons or []) if isinstance(s, dict) and s.get('id') is not None}
    if not day_set:
        return credits

    for sid, req_list in (availability or {}).items():
        if sid not in credits:
            continue
        unavailable_dates = set()
        for req in req_list or []:
            if req.get('request_type') not in ('unavailable', 'study_leave'):
                continue
            raw = req.get('date')
            if isinstance(raw, str):
                if raw in day_set:
                    unavailable_dates.add(raw)
            elif isinstance(raw, datetime.date):
                if raw.isoformat() in day_set:
                    unavailable_dates.add(raw.isoformat())
        credits[sid] = len(unavailable_dates) // window
    return credits

#############################################
# Half-year horizon helpers
#############################################

def get_strict_published_schedule(year: int, month: int):
    db = get_db()
    return db.execute(
        text(
            f"""
            SELECT version, version_name, schedule_data
            FROM saved_schedule_versions
            WHERE year = :y AND month = :m AND published = {sql_true()}
            ORDER BY version DESC
            LIMIT 1
            """
        ),
        {"y": year, "m": month}
    ).mappings().fetchone()


def get_published_schedule_version(year: int, month: int):
    row = get_strict_published_schedule(year, month)
    if not row or row.get("schedule_data") in (None, ""):
        return None
    data = row["schedule_data"]
    try:
        import json
        return data if isinstance(data, dict) else json.loads(data)
    except Exception:
        return None

def get_horizon_prior_levels_and_credit(year: int, month: int, surgeons: list):
    """
    Aggregate prior counts per level and unavailability credit over the same half‑year
    up to but excluding (year, month).
    Returns {
      'prior_levels': { '1A':{sid:cnt}, '1B':{...}, '2A':{...}, '2B':{...}, '3':{...}, '4':{...} },
      'prior_unavail_days': {sid: days},
      'prior_unavail_credit_calls': {sid: credit_calls}
    }
    """
    import calendar as _cal
    import datetime as _dt

    id_by_name = {s["name"]: int(s["id"]) for s in surgeons if s.get("name") and s.get("id") is not None}
    all_ids = [int(s["id"]) for s in surgeons if s.get("id") is not None]
    levels = ["1A","1B","Urology","2A","2B","3","4"]
    prior_levels = {L: {sid: 0 for sid in all_ids} for L in levels}
    # Per-day deduplicated Level-1 (1A or 1B) day count: a surgeon who held both
    # 1A and 1B on the same published day counts as ONE Level-1 call that day,
    # matching the live solver's once-per-day rule. The scheduler uses this for
    # the 1A+1B cohort fairness horizon total instead of prior 1A + prior 1B.
    prior_level1_days = {sid: 0 for sid in all_ids}

    # Determine half-year window
    if 1 <= month <= 6:
        start_month, end_month_excl = 1, 7
    else:
        start_month, end_month_excl = 7, 13
    months = [m for m in range(start_month, min(month, end_month_excl))]

    # Accumulate prior level counts from published schedules
    for m in months:
        sched = get_published_schedule_version(year, m)
        if not sched:
            continue
        for day_str, assigns in (sched or {}).items():
            if not isinstance(assigns, dict):
                continue
            for L in levels:
                name = assigns.get(L)
                if not name:
                    continue
                sid = id_by_name.get(name)
                if sid is None:
                    continue
                prior_levels[L][sid] = prior_levels[L].get(sid, 0) + 1
            # Count each surgeon at most once per day for Level-1 (1A or 1B).
            lvl1_sids_today = set()
            for L in ("1A", "1B"):
                name = assigns.get(L)
                if not name:
                    continue
                sid = id_by_name.get(name)
                if sid is not None:
                    lvl1_sids_today.add(sid)
            for sid in lvl1_sids_today:
                prior_level1_days[sid] = prior_level1_days.get(sid, 0) + 1

    # Compute unavailability credit across same window (up to month-1)
    # Range: [year-start_month-01, year-(month-1)-last_day]
    if months:
        start_date = _dt.date(year, months[0], 1)
        last_m = months[-1]
        last_day = _cal.monthrange(year, last_m)[1]
        end_date = _dt.date(year, last_m, last_day)
    else:
        start_date = end_date = None

    prior_unavail_days = {sid: 0 for sid in all_ids}
    if start_date and end_date:
        db = get_db()
        rows = db.execute(
            text(
                """
                SELECT surgeon_id, date
                FROM surgeon_availability
                WHERE request_type IN ('unavailable','study_leave')
                  AND date >= :start_d AND date <= :end_d
                """
            ),
            {"start_d": start_date, "end_d": end_date}
        ).mappings().all()
        for r in rows:
            try:
                sid = int(r["surgeon_id"]) if r.get("surgeon_id") is not None else None
            except Exception:
                continue
            if sid in prior_unavail_days:
                prior_unavail_days[sid] += 1

    # Convert days to credit calls using global config
    cfg = get_global_config()
    try:
        unavail_credit_days = int(cfg.get("unavail_credit_days", "7"))
    except Exception:
        unavail_credit_days = 7
    if unavail_credit_days < 1:
        unavail_credit_days = 7
    prior_unavail_credit_calls = {
        sid: (prior_unavail_days.get(sid, 0) // unavail_credit_days)
        for sid in all_ids
    }

    return {
        "prior_levels": prior_levels,
        "prior_level1_days": prior_level1_days,
        "prior_unavail_days": prior_unavail_days,
        "prior_unavail_credit_calls": prior_unavail_credit_calls,
    }


def get_half_year_months_before(month: int):
    """
    Return prior months in the current half-year window.
    - For Jan..Jun: Jan through month-1
    - For Jul..Dec: Jul through month-1
    """
    if month < 1 or month > 12:
        return []
    if 1 <= month <= 6:
        start_month, end_month_excl = 1, 7
    else:
        start_month, end_month_excl = 7, 13
    return [m for m in range(start_month, min(month, end_month_excl))]


def build_half_year_cohort_summary(year: int, month: int, surgeons: list | None = None):
    """
    Build retrospective Jan/Jul-to-date cohort counts, never monthly solver targets.
    Data source: published schedules only (via get_published_schedule_version).
    """
    if surgeons is None:
        surgeons = get_all_surgeons()

    surgeons = [s for s in surgeons if not s.get("nlth")]
    levels = ["1A", "1B", "Urology", "2A", "2B", "3", "4", "_actual_call_days"]
    months = get_half_year_months_before(month)
    id_by_name = {s.get("name"): int(s["id"]) for s in surgeons if s.get("name") and s.get("id") is not None}
    counts_by_sid = {int(s["id"]): {L: 0 for L in levels} for s in surgeons if s.get("id") is not None}
    # Per-day deduplicated Level-1 (1A or 1B) day count, so a surgeon shown in
    # both 1A and 1B on the same published day counts once for the G1 cohort.
    level1_days_by_sid = {int(s["id"]): 0 for s in surgeons if s.get("id") is not None}

    for m in months:
        sched = get_published_schedule_version(year, m)
        if not sched:
            continue
        month_counts, month_level1_days = accumulate_name_schedule_counts(sched, surgeons)
        for sid in counts_by_sid:
            for level in levels:
                counts_by_sid[sid][level] += month_counts.get(sid, {}).get(level, 0)
            level1_days_by_sid[sid] += month_level1_days.get(sid, 0)

    def has_level(surgeon_obj, level):
        return level in parse_call_levels(surgeon_obj.get("call_levels", ""))

    group1_members = sorted([s for s in surgeons if has_level(s, "1A") or has_level(s, "1B")], key=lambda s: s.get("name", ""))
    group2_members = sorted([s for s in surgeons if get_level2_group(s) in (1, 2, 3)], key=lambda s: s.get("name", ""))
    group4_l2_ids = {int(s["id"]) for s in surgeons if s.get("id") is not None and get_level2_group(s) == 4}
    level34_ids = get_level34_subgroup_ids(surgeons)
    group3_members = sorted(
        [
            s for s in surgeons
            if (
                has_level(s, "3")
                or (s.get("id") is not None and int(s["id"]) in group4_l2_ids)
            )
            and (s.get("id") is None or int(s["id"]) not in level34_ids)
        ],
        key=lambda s: s.get("name", ""),
    )
    group4_members = sorted(
        [s for s in surgeons if has_level(s, "4")],
        key=lambda s: s.get("name", ""),
    )

    def g3_count(sid):
        return g3_balance_count_for_sid(sid, counts_by_sid.get(sid, {}), group4_l2_ids)

    def g4_count(sid):
        return g4_balance_count_for_sid(sid, counts_by_sid.get(sid, {}), level34_ids)

    group_definitions = [
        ("g1", "G1 (primary calls)", group1_members, lambda sid: counts_by_sid.get(sid, {}).get("_actual_call_days", 0)),
        ("g2", "G2 (including exceptional 1A)", group2_members, lambda sid: counts_by_sid.get(sid, {}).get("_actual_call_days", 0)),
        ("g3", "G3 (3 +2B if grp4)", group3_members, g3_count),
        ("g4", "G4 (4 +3 if 3+4)", group4_members, g4_count),
    ]

    groups = []
    for key, label, members, getter in group_definitions:
        rows = []
        member_counts = []
        for surgeon_obj in members:
            sid = int(surgeon_obj.get("id"))
            count = int(getter(sid))
            member_counts.append(count)
            rows.append(
                {
                    "surgeon_id": sid,
                    "name": surgeon_obj.get("name", ""),
                    "count": count,
                    "manual_call_credit": int(surgeon_obj.get("manual_call_credit", 0) or 0),
                }
            )
        avg = (sum(member_counts) / len(member_counts)) if member_counts else 0.0
        for row in rows:
            delta = row["count"] - avg
            if delta > 0:
                status = "above"
            elif delta < 0:
                status = "below"
            else:
                status = "at"
            row["delta"] = round(delta, 2)
            row["status"] = status
        groups.append(
            {
                "key": key,
                "label": label,
                "average": round(avg, 2),
                "members": rows,
            }
        )

    if 1 <= month <= 6:
        window_start_month = 1
    else:
        window_start_month = 7

    return {
        "year": year,
        "month": month,
        "period": "historical_half_year",
        "window_start_month": window_start_month,
        "months_included": months,
        "groups": groups,
    }

#############################################
# Prior last-two storage
#############################################

def get_prior_last_two(year: int, month: int):
    db = get_db()
    row = db.execute(text("SELECT m2, m1 FROM prior_last_two WHERE year = :y AND month = :m"), {"y": year, "m": month}).mappings().fetchone()
    if not row:
        return {"m2": {}, "m1": {}}
    def to_dict(val):
        if isinstance(val, dict):
            return val
        if val is None:
            return {}
        try:
            return json.loads(val)
        except Exception:
            return {}
    return {"m2": to_dict(row["m2"]), "m1": to_dict(row["m1"]) }


def resolve_prior_context(year: int, month: int, surgeons, overrides=None, confirmed_empty=False):
    """Resolve prior rest/weekend history without storing or inventing assignments.

    Published history supplies the baseline. Saved and submitted ``m2``/``m1``
    dictionaries apply role corrections, including explicit blanks. An empty
    dictionary is *not* confirmation: use ``__confirmed_empty__`` for a date
    known to have no calls. Submitted overrides may alternatively use ISO dates.
    """
    first = datetime.date(int(year), int(month), 1)
    previous_last = first - datetime.timedelta(days=1)
    dates = {"m2": (first - datetime.timedelta(days=2)).isoformat(),
             "m1": previous_last.isoformat()}
    levels = ("1A", "1B", "Urology", "2A", "2B", "3", "4")
    by_id = {int(s["id"]): str(s.get("name", "")) for s in surgeons if s.get("id") is not None}
    by_name = {name: sid for sid, name in by_id.items() if name}
    published = get_published_schedule_version(previous_last.year, previous_last.month)
    saved = get_prior_last_two(int(year), int(month))
    overrides = overrides or {}
    errors = []
    if not isinstance(overrides, dict):
        errors.append("Previous-month corrections must be an object keyed by m2/m1 or date.")
        overrides = {}
    for key in overrides:
        if key not in {*dates, *dates.values()}:
            errors.append(f"Unexpected prior-history date or key: {key}.")

    def normalize_row(row, label, manual=False):
        if not isinstance(row, dict):
            errors.append(f"{label}: prior assignments must be an object.")
            return {}
        normalized = {}
        for level, value in row.items():
            if level == "__confirmed_empty__":
                continue
            if level not in levels:
                errors.append(f"{label}: unknown duty {level}.")
                continue
            if isinstance(value, bool):
                errors.append(f"{label} {level}: a surgeon ID cannot be a boolean.")
                continue
            if value in (None, "", -1, 0, "-1", "0"):
                normalized[level] = None
                continue
            # Stored published schedules use names; manual corrections usually use IDs.
            if not manual and isinstance(value, str) and not value.isdigit():
                normalized[level] = str(value)
                continue
            try:
                sid = int(value)
            except (TypeError, ValueError):
                sid = by_name.get(str(value))
            if sid not in by_id:
                errors.append(f"{label} {level}: unknown surgeon {value}.")
                continue
            normalized[level] = by_id[sid]
        return normalized

    weekend_schedule = {}
    if isinstance(published, dict):
        for date_key, row in published.items():
            try:
                day = datetime.date.fromisoformat(str(date_key))
            except (TypeError, ValueError):
                continue
            if day.year == previous_last.year and day.month == previous_last.month:
                weekend_schedule[day.isoformat()] = normalize_row(row, day.isoformat())
    published_available = bool(weekend_schedule)

    def confirmed_for(alias, date_key):
        if confirmed_empty is True:
            return True
        if isinstance(confirmed_empty, dict):
            return confirmed_empty.get(alias) is True or confirmed_empty.get(date_key) is True
        if isinstance(confirmed_empty, (list, tuple, set)):
            return alias in confirmed_empty or date_key in confirmed_empty
        return False

    schedule, sources, corrections, missing = {}, {}, {}, []
    for alias, date_key in dates.items():
        has_published_day = date_key in weekend_schedule
        row = dict(weekend_schedule.get(date_key, {}))
        source = "published" if has_published_day else "missing"
        combined_correction = {}
        for raw_correction in (saved.get(alias, {}), overrides.get(alias, overrides.get(date_key, {}))):
            if not raw_correction:
                continue
            if not isinstance(raw_correction, dict):
                errors.append(f"{date_key}: prior corrections must be an object.")
                continue
            explicit_empty = raw_correction.get("__confirmed_empty__") is True
            if explicit_empty:
                row = {level: None for level in levels}
                source = "confirmed_empty"
            normalized = normalize_row(raw_correction, date_key, manual=True)
            if normalized:
                row.update(normalized)
                source = "manual" if any(v is not None for v in row.values()) else "confirmed_empty"
            combined_correction.update(raw_correction)
        if source == "missing" and confirmed_for(alias, date_key):
            row = {level: None for level in levels}
            combined_correction["__confirmed_empty__"] = True
            source = "confirmed_empty"
        if source == "missing":
            missing.append(date_key)
        else:
            schedule[date_key] = {level: row.get(level) for level in levels}
            weekend_schedule[date_key] = dict(schedule[date_key])
        corrections[alias] = combined_correction
        sources[date_key] = source

    warnings = []
    if missing:
        warnings.append("Previous-month call history is missing for " + ", ".join(missing) +
                        ". Enter the calls or explicitly confirm no calls before generation.")
    if not published_available:
        warnings.append("No published previous-month schedule is available; successive-weekend checks use only entered history.")
    return {
        "schedule": schedule,
        "previous_weekend_schedule": weekend_schedule,
        "dates": dates,
        "corrections": corrections,
        "missing_dates": missing,
        "needs_confirmation": bool(missing),
        "warnings": warnings,
        "errors": errors,
        "sources": sources,
        "published_available": published_available,
        "previous_weekend_history_missing": not published_available,
        "previous_year": previous_last.year,
        "previous_month": previous_last.month,
    }

def save_prior_last_two(year: int, month: int, m2: dict, m1: dict):
    db = get_db()
    with db.begin():
        stmt = text(
            f"""
            INSERT INTO prior_last_two (year, month, m2, m1, updated_at)
            VALUES (:y, :m, {json_cast('m2')}, {json_cast('m1')}, {sql_now()})
            ON CONFLICT (year, month) DO UPDATE
            SET m2 = EXCLUDED.m2, m1 = EXCLUDED.m1, updated_at = {sql_now()}
            """
        )
        db.execute(stmt, {"y": year, "m": month, "m2": json.dumps(m2 or {}), "m1": json.dumps(m1 or {})})


def get_monthly_nlth(year: int, month: int):
    """Return the surgeon_id designated as the NLTH surgeon for (year, month), or None."""
    db = get_db()
    row = db.execute(
        text("SELECT surgeon_id FROM monthly_nlth WHERE year = :y AND month = :m"),
        {"y": int(year), "m": int(month)},
    ).mappings().fetchone()
    if not row:
        return None
    sid = row["surgeon_id"]
    try:
        return int(sid) if sid is not None else None
    except Exception:
        return None


def get_monthly_nlth_map(year: int, months):
    """Return {month: surgeon_id} for the given year and list of months (missing/blank -> None)."""
    result = {int(m): None for m in months}
    if not months:
        return result
    db = get_db()
    rows = db.execute(
        text("SELECT month, surgeon_id FROM monthly_nlth WHERE year = :y"),
        {"y": int(year)},
    ).mappings().all()
    for r in rows:
        m = int(r["month"])
        if m in result:
            sid = r["surgeon_id"]
            try:
                result[m] = int(sid) if sid is not None else None
            except Exception:
                result[m] = None
    return result


def set_monthly_nlth(year: int, month: int, surgeon_id):
    """Upsert the NLTH surgeon for (year, month). Pass surgeon_id=None to clear it."""
    db = get_db()
    try:
        sid = int(surgeon_id) if surgeon_id not in (None, "", "0", 0) else None
    except Exception:
        sid = None
    with db.begin():
        stmt = text(
            """
            INSERT INTO monthly_nlth (year, month, surgeon_id)
            VALUES (:y, :m, :sid)
            ON CONFLICT (year, month) DO UPDATE
            SET surgeon_id = EXCLUDED.surgeon_id
            """
        )
        db.execute(stmt, {"y": int(year), "m": int(month), "sid": sid})


def apply_monthly_nlth(surgeons, year, month):
    """Mutate the surgeons list so that only the NLTH surgeon for (year, month) has nlth=True.

    The per-surgeon `nlth` flag is now driven entirely by the monthly assignment,
    so any stale per-surgeon value is overridden here before the solver runs.
    """
    try:
        nlth_sid = get_monthly_nlth(year, month)
    except Exception:
        nlth_sid = None
    for s in surgeons:
        s["nlth"] = (nlth_sid is not None and s.get("id") == nlth_sid)
    return surgeons
