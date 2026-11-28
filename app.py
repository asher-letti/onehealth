import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from flask import Flask, abort, redirect, render_template, request, url_for

from init_db import HISTORY_DDL, REFERRALS_DDL

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "camp.db")
CAMPS = ["Diabetes", "Blood Pressure"]
OVERDUE_DAYS = 14
MAX_REASON_LENGTH = 500
MAX_APPOINTMENT_DAYS_AHEAD = 365
BUSY_WAIT_SECONDS = 30  # how long a save waits for another save to finish (minimum 5)

app = Flask(__name__)

# Database files that have already been checked/upgraded in this run.
_schema_ready = set()
_schema_lock = threading.Lock()


def ensure_schema(path):
    """Make an older camp.db work with the audit trail.

    - Creates the history table if it is missing.
    - Rebuilds referrals if its status check does not yet allow 'voided'
      (SQLite cannot change a CHECK in place). No rows are lost.
    """
    con = sqlite3.connect(path, timeout=BUSY_WAIT_SECONDS)
    try:
        sql_row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'referrals'"
        ).fetchone()
        if sql_row is None:
            return  # No referrals table at all; nothing to upgrade.
        if "voided" not in sql_row[0]:
            con.executescript("DROP TABLE IF EXISTS referrals_new;")
            con.executescript(REFERRALS_DDL.format(name="referrals_new"))
            con.executescript(
                """
                INSERT INTO referrals_new
                    (id, name, phone, camp, camp_date, status, appointment_date, updated_at)
                SELECT id, name, phone, camp, camp_date, status, appointment_date, updated_at
                FROM referrals;
                DROP TABLE referrals;
                ALTER TABLE referrals_new RENAME TO referrals;
                """
            )
        con.executescript(HISTORY_DDL)
        con.commit()
    finally:
        con.close()


def get_db(manual_transactions=False):
    """Open a connection that waits for a busy database instead of failing.

    manual_transactions=True is used by transaction(), which issues its own
    BEGIN / COMMIT / ROLLBACK.
    """
    if DB not in _schema_ready:
        with _schema_lock:  # only one request upgrades the file; the rest wait
            if DB not in _schema_ready:
                ensure_schema(DB)
                _schema_ready.add(DB)
    kwargs = {"isolation_level": None} if manual_transactions else {}
    con = sqlite3.connect(DB, timeout=BUSY_WAIT_SECONDS, **kwargs)
    con.execute(f"PRAGMA busy_timeout = {int(BUSY_WAIT_SECONDS * 1000)}")
    con.row_factory = sqlite3.Row
    return con


@app.errorhandler(sqlite3.OperationalError)
def database_busy(error):
    if "locked" in str(error).lower():
        camp = clean_camp(request.form.get("camp", request.args.get("camp", "")))
        return back_to_list(
            camp, "The system is busy right now. Please wait a moment and try again."
        )
    raise error


@contextmanager
def transaction():
    """One all-or-nothing write: the status change and its history row together.

    BEGIN IMMEDIATE takes the write lock up front. If another save holds it, we
    wait (up to the busy timeout) rather than failing. Any error after that point
    rolls everything back, so no partial history is left behind.
    """
    con = get_db(manual_transactions=True)
    try:
        con.execute("BEGIN IMMEDIATE")
    except BaseException:
        con.close()
        raise
    try:
        yield con
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


_DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)


def parse_date(text):
    """Return a date, or None unless the text is exactly a real YYYY-MM-DD date."""
    if not isinstance(text, str) or not _DATE_PATTERN.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def clean_camp(value):
    """Only allow a known camp name; anything else means 'All'."""
    return value if value in CAMPS else ""


def back_to_list(camp, error=None):
    return redirect(url_for("index", camp=camp or None, error=error or None))


def undo_target(history_rows):
    """Find the change that 'Undo last change' would reverse.

    history_rows: this referral's history, oldest first. Every undo cancels the
    most recent change that has not been undone yet, so pressing Undo
    repeatedly steps further back instead of flipping between two states.
    """
    stack = []
    for h in history_rows:
        if h["action"] == "undo":
            if stack:
                stack.pop()
        elif h["action"] in ("booked", "called"):
            stack.append(h)
    return stack[-1] if stack else None


def apply_change(con, referral_id, action, new_status, new_appt, note=None):
    """Update a referral and write the matching history row.

    Returns None on success, or a plain-language error message.
    Must be called inside transaction().
    """
    row = con.execute(
        "SELECT status, appointment_date FROM referrals WHERE id = ?", (referral_id,)
    ).fetchone()
    if row is None:
        return None  # Unknown id: ignored, as before.
    if row["status"] == "voided":
        return "That referral has been voided and can no longer be changed."

    if (
        action in ("booked", "called")
        and row["status"] == new_status
        and row["appointment_date"] == new_appt
    ):
        return f"Already marked as {new_status}."

    stamp = now_text()
    con.execute(
        "UPDATE referrals SET status = ?, appointment_date = ?, updated_at = ? WHERE id = ?",
        (new_status, new_appt, stamp, referral_id),
    )
    con.execute(
        """INSERT INTO history
           (referral_id, action, old_status, new_status,
            old_appointment_date, new_appointment_date, note, changed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            referral_id,
            action,
            row["status"],
            new_status,
            row["appointment_date"],
            new_appt,
            note,
            stamp,
        ),
    )
    return None


def check_appointment(appt_day, camp_date_text):
    """Return a plain-language problem with the appointment date, or None if it is fine."""
    camp_day = parse_date(camp_date_text)
    if camp_day is not None and appt_day < camp_day:
        return (
            f"The appointment date cannot be before the camp date ({camp_day.isoformat()})."
        )
    today = date.today()
    if appt_day < today:
        return "The appointment date cannot be in the past."
    if appt_day > today + timedelta(days=MAX_APPOINTMENT_DAYS_AHEAD):
        return "The appointment date cannot be more than 365 days from today."
    return None


@app.route("/")
def index():
    camp = clean_camp(request.args.get("camp", ""))
    con = get_db()

    if camp:
        rows = con.execute(
            "SELECT * FROM referrals WHERE status != 'voided' AND camp = ? ORDER BY camp_date, id",
            (camp,),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM referrals WHERE status != 'voided' ORDER BY camp_date, id"
        ).fetchall()

    history_by_referral = {}
    for h in con.execute(
        "SELECT referral_id, action, old_status, old_appointment_date FROM history ORDER BY id"
    ):
        history_by_referral.setdefault(h["referral_id"], []).append(h)
    con.close()

    today = date.today()
    referrals = []
    counts = {"waiting": 0, "booked": 0, "called": 0}
    overdue_count = 0
    for r in rows:
        item = dict(r)
        camp_day = parse_date(r["camp_date"])
        item["date_ok"] = camp_day is not None
        item["overdue"] = (
            r["status"] == "waiting"
            and camp_day is not None
            and (today - camp_day).days > OVERDUE_DAYS
        )
        item["can_undo"] = undo_target(history_by_referral.get(r["id"], [])) is not None
        overdue_count += item["overdue"]
        counts[r["status"]] += 1
        referrals.append(item)

    return render_template(
        "index.html",
        referrals=referrals,
        counts=counts,
        overdue_count=overdue_count,
        camps=CAMPS,
        selected_camp=camp,
        overdue_days=OVERDUE_DAYS,
        today=today.isoformat(),
        error=request.args.get("error", ""),
    )


@app.post("/referral/<int:referral_id>/booked")
def mark_booked(referral_id):
    camp = clean_camp(request.form.get("camp", ""))
    appt_day = parse_date(request.form.get("appointment_date", "").strip())
    if appt_day is None:
        return back_to_list(camp, "Please pick a valid appointment date.")
    appt = appt_day.isoformat()

    with transaction() as con:
        row = con.execute(
            "SELECT camp_date FROM referrals WHERE id = ?", (referral_id,)
        ).fetchone()
        error = check_appointment(appt_day, row["camp_date"]) if row else None
        if not error:
            error = apply_change(con, referral_id, "booked", "booked", appt)
    return back_to_list(camp, error)


@app.post("/referral/<int:referral_id>/called")
def mark_called(referral_id):
    camp = clean_camp(request.form.get("camp", ""))
    with transaction() as con:
        current = con.execute(
            "SELECT appointment_date FROM referrals WHERE id = ?", (referral_id,)
        ).fetchone()
        # Marking someone as called leaves their appointment date as it was.
        error = apply_change(
            con,
            referral_id,
            "called",
            "called",
            current["appointment_date"] if current else None,
        )
    return back_to_list(camp, error)


@app.post("/referral/<int:referral_id>/undo")
def undo_last_change(referral_id):
    camp = clean_camp(request.form.get("camp", ""))
    with transaction() as con:
        past = con.execute(
            "SELECT id, action, old_status, old_appointment_date FROM history "
            "WHERE referral_id = ? ORDER BY id",
            (referral_id,),
        ).fetchall()
        target = undo_target(past)
        if target is None:
            return back_to_list(camp, "There is nothing to undo for this person.")
        label = {"booked": "Marked booked", "called": "Marked called"}[target["action"]]
        error = apply_change(
            con,
            referral_id,
            "undo",
            target["old_status"],
            target["old_appointment_date"],
            note=f"Undid: {label} (change #{target['id']})",
        )
    return back_to_list(camp, error)


@app.post("/referral/<int:referral_id>/void")
def void_referral(referral_id):
    camp = clean_camp(request.form.get("camp", ""))
    reason = request.form.get("reason", "").strip()
    if not reason:
        return back_to_list(camp, "Please type a reason for voiding this referral.")
    if len(reason) > MAX_REASON_LENGTH:
        return back_to_list(
            camp, f"Please keep the reason under {MAX_REASON_LENGTH} characters."
        )

    with transaction() as con:
        current = con.execute(
            "SELECT appointment_date FROM referrals WHERE id = ?", (referral_id,)
        ).fetchone()
        error = apply_change(
            con,
            referral_id,
            "void",
            "voided",
            current["appointment_date"] if current else None,
            note=reason,
        )
    return back_to_list(camp, error)


@app.route("/referral/<int:referral_id>/history")
def history(referral_id):
    con = get_db()
    referral = con.execute(
        "SELECT * FROM referrals WHERE id = ?", (referral_id,)
    ).fetchone()
    if referral is None:
        con.close()
        abort(404)
    entries = con.execute(
        "SELECT * FROM history WHERE referral_id = ? ORDER BY id DESC", (referral_id,)
    ).fetchall()
    con.close()
    return render_template(
        "history.html",
        referral=referral,
        entries=entries,
        camp=clean_camp(request.args.get("camp", "")),
    )


if __name__ == "__main__":
    app.run(debug=True)
