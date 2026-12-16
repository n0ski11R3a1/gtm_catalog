import json
import math
import re
from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

import db


bp = Blueprint("cashbook", __name__, url_prefix="/admin")
MONEY_GROUPS = ("cash", "digital", "bank", "other")
DENOMINATIONS = (10000, 5000, 1000, 500, 200, 100, 50, 20, 10)


def _connection():
    return db.get_db_connection()


def _migrate_legacy_column_names(conn):
    legacy_columns = {
        "money_entries": {
            "edate": "entry_date",
            "grp": "group_key",
            "by_user": "actor",
            "denom": "denomination_json",
        },
        "cashbox_days": {
            "cdate": "cash_date",
            "diff": "difference",
            "diff_reason": "difference_reason",
        },
        "cashbox_entries": {
            "edate": "entry_date",
            "dest": "destination",
            "by_user": "actor",
            "denom": "denomination_json",
        },
    }
    optional_columns = {
        "money_entries": {"denomination_json": "TEXT"},
        "cashbox_days": {"opening_denom": "TEXT"},
        "cashbox_entries": {"denomination_json": "TEXT"},
    }
    for table in legacy_columns.keys() | optional_columns.keys():
        columns = {
            row["name"] for row in conn.execute(
                f'PRAGMA table_info("{table}")'
            ).fetchall()
        }
        for old_name, new_name in legacy_columns[table].items():
            if old_name in columns and new_name not in columns:
                conn.execute(
                    f'ALTER TABLE "{table}" RENAME COLUMN "{old_name}" TO "{new_name}"'
                )
                columns.remove(old_name)
                columns.add(new_name)
        for column, definition in optional_columns[table].items():
            if columns and column not in columns:
                conn.execute(
                    f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}'
                )
                columns.add(column)


def _ensure_schema():
    conn = _connection()
    try:
        _migrate_legacy_column_names(conn)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS money_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_date TEXT NOT NULL,
                group_key TEXT NOT NULL,
                direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
                amount REAL NOT NULL CHECK (amount > 0),
                note TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_money_entries_date
                ON money_entries(entry_date, id);
            CREATE TABLE IF NOT EXISTS money_opening_balances (
                group_key TEXT PRIMARY KEY,
                amount REAL NOT NULL DEFAULT 0,
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS cashbox_days (
                cash_date TEXT PRIMARY KEY,
                opening REAL,
                opening_denom TEXT,
                status TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'counted', 'closed')),
                book_closing REAL,
                counted REAL,
                counted_denom TEXT,
                difference REAL,
                difference_reason TEXT NOT NULL DEFAULT '',
                counted_by TEXT,
                verified_by TEXT,
                verified_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS cashbox_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_date TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('manual', 'topup', 'adjust')),
                direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
                destination TEXT,
                amount REAL NOT NULL CHECK (amount > 0),
                denomination_json TEXT,
                note TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_cashbox_entries_date
                ON cashbox_entries(entry_date, id);
            CREATE TABLE IF NOT EXISTS finance_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL DEFAULT '',
                event_type TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        expense_columns = {
            row["name"] for row in conn.execute(
                "PRAGMA table_info(operating_expenses)"
            ).fetchall()
        }
        if "payment_method" not in expense_columns:
            conn.execute(
                "ALTER TABLE operating_expenses "
                "ADD COLUMN payment_method TEXT NOT NULL DEFAULT 'cash'"
            )
        if "denomination_json" not in expense_columns:
            conn.execute(
                "ALTER TABLE operating_expenses "
                "ADD COLUMN denomination_json TEXT"
            )
        conn.commit()
    finally:
        conn.close()


@bp.before_request
def ensure_cashbook_schema():
    _ensure_schema()


def _actor():
    return str(session.get("admin_username") or "Staff")[:120]


def _is_owner():
    staff_user_id = session.get("staff_user_id")
    if not staff_user_id:
        return bool(session.get("admin"))
    user = db.get_staff_user(staff_user_id)
    return bool(user and user["active"] and user["role_name"] == "owner")


def _valid_date(value, fallback=None):
    value = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return fallback
    try:
        date.fromisoformat(value)
    except ValueError:
        return fallback
    return value


def _route_date(value):
    day = _valid_date(value)
    if day is None:
        abort(404)
    return day


def _amount(raw):
    try:
        value = round(float(str(raw or "0").replace(",", "")), 2)
    except (TypeError, ValueError):
        raise ValueError("Enter a valid amount.") from None
    if not math.isfinite(value):
        raise ValueError("Amount must be finite.")
    return value


def _denominations(form, prefix):
    counts = {}
    found = False
    for denomination in DENOMINATIONS:
        raw = form.get(f"{prefix}{denomination}")
        if raw is None or raw == "":
            continue
        found = True
        try:
            count = int(raw)
        except (TypeError, ValueError):
            raise ValueError("Denomination counts must be whole numbers.") from None
        if count < 0 or count > 1000000:
            raise ValueError("Denomination counts must be between 0 and 1,000,000.")
        if count:
            counts[str(denomination)] = count
    if not found:
        return None, None
    total = sum(int(key) * count for key, count in counts.items())
    return json.dumps(counts, sort_keys=True), float(total)


def _audit(conn, event_type, details):
    conn.execute(
        "INSERT INTO finance_audit_log (actor, event_type, details) VALUES (?, ?, ?)",
        (_actor(), event_type, details[:500]),
    )


def _method_group(method):
    value = str(method or "cash").strip().lower()
    value = {"bank_transfer": "bank"}.get(value, value)
    return value if value in MONEY_GROUPS else "other"


def _auto_lines(conn, day=None):
    lines = []
    payment_sql = """
        SELECT id, amount, paid_on, method, note, created_by
        FROM order_payments WHERE 1=1
    """
    settlement_sql = """
        SELECT id, amount_ks AS amount, payment_date AS paid_on,
               method, reference, paid_by
        FROM supplier_settlement_payments
    """
    prepayment_sql = """
        SELECT id, amount_ks AS amount, payment_date AS paid_on,
               method, reference, paid_by
        FROM purchase_order_prepayments
        WHERE settlement_payment_id IS NULL
    """
    expense_sql = """
        SELECT id, amount, spent_on AS paid_on, payment_method AS method,
               note, created_by FROM operating_expenses
    """
    for sql, category, direction in (
        (payment_sql, "Customer payment", "in"),
        (settlement_sql, "Supplier settlement payment", "out"),
        (prepayment_sql, "Supplier prepayment", "out"),
        (expense_sql, "Operating expense", "out"),
    ):
        for row in conn.execute(sql).fetchall():
            paid_on = str(row["paid_on"] or "")[:10]
            if day and paid_on != day:
                continue
            if not paid_on:
                continue
            lines.append({
                "date": paid_on,
                "group": _method_group(row["method"]),
                "direction": direction,
                "amount": float(row["amount"] or 0),
                "label": (
                    f"{category} · {row['reference']}"
                    if "reference" in row.keys() and row["reference"]
                    else category
                ),
                "source": category.lower().replace(" ", "_"),
                "source_id": row["id"],
                "actor": row["created_by"] if "created_by" in row.keys() else (
                    row["paid_by"] if "paid_by" in row.keys() else ""
                ),
            })
    capital_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='capital_cashbook_entries'"
    ).fetchone()
    if capital_table:
        sql = "SELECT * FROM capital_cashbook_entries"
        args = ()
        if day:
            sql += " WHERE entry_date=?"
            args = (day,)
        sql += " ORDER BY entry_date DESC, id DESC"
        for row in conn.execute(sql, args).fetchall():
            lines.append({
                "date": row["entry_date"],
                "group": row["group_key"],
                "direction": row["direction"],
                "amount": float(row["amount"]),
                "label": row["label"],
                "source": row["source_type"],
                "source_id": row["source_id"],
                "actor": row["actor"],
            })
    return lines


def _manual_money_lines(conn, day=None):
    sql = "SELECT * FROM money_entries"
    args = ()
    if day:
        sql += " WHERE entry_date=?"
        args = (day,)
    sql += " ORDER BY entry_date DESC, id DESC"
    rows = conn.execute(sql, args).fetchall()
    return [{
        "date": row["entry_date"],
        "group": row["group_key"],
        "direction": row["direction"],
        "amount": float(row["amount"]),
        "label": row["note"] or "Manual money entry",
        "source": "manual",
        "source_id": row["id"],
        "actor": row["actor"],
    } for row in rows]


def _cashbox_lines(conn, day):
    lines = [
        row for row in _auto_lines(conn, day)
        if row["group"] == "cash"
    ]
    lines.extend(
        row for row in _manual_money_lines(conn, day)
        if row["group"] == "cash"
    )
    for row in conn.execute(
        "SELECT * FROM cashbox_entries WHERE entry_date=? ORDER BY id", (day,)
    ).fetchall():
        if row["kind"] == "topup":
            label = f"Cash transfer to {row['destination'] or 'bank'}"
        else:
            label = row["note"] or (
                "Cash adjustment" if row["kind"] == "adjust" else "Manual cash entry"
            )
        lines.append({
            "date": day,
            "group": "cash",
            "direction": row["direction"],
            "amount": float(row["amount"]),
            "label": label,
            "source": "cashbox",
            "source_id": row["id"],
            "actor": row["actor"],
            "denomination_json": row["denomination_json"],
        })
    return lines


def _cashbox_totals(conn, day):
    incoming = outgoing = 0.0
    for line in _cashbox_lines(conn, day):
        if line["direction"] == "in":
            incoming += line["amount"]
        else:
            outgoing += line["amount"]
    return incoming, outgoing


def _last_counted(conn, before):
    return conn.execute(
        """
        SELECT * FROM cashbox_days
        WHERE cash_date < ? AND status='closed' AND counted IS NOT NULL
        ORDER BY cash_date DESC LIMIT 1
        """,
        (before,),
    ).fetchone()


def _pending_prior_day(conn, before):
    return conn.execute(
        """
        SELECT cash_date, status FROM cashbox_days
        WHERE cash_date < ? AND status != 'closed'
        ORDER BY cash_date DESC LIMIT 1
        """,
        (before,),
    ).fetchone()


def _cashbox_day(conn, day, create=False):
    row = conn.execute(
        "SELECT * FROM cashbox_days WHERE cash_date=?", (day,)
    ).fetchone()
    if row is None and create:
        conn.execute(
            "INSERT OR IGNORE INTO cashbox_days (cash_date) VALUES (?)", (day,)
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM cashbox_days WHERE cash_date=?", (day,)
        ).fetchone()
    return row


def _cashbox_figures(conn, day, row=None):
    row = row if row is not None else _cashbox_day(conn, day)
    incoming, outgoing = _cashbox_totals(conn, day)
    previous = _last_counted(conn, day)
    if row and row["status"] == "closed":
        live_opening = float(row["opening"] or 0)
        live_book = live_opening + incoming - outgoing
        frozen_book = float(row["book_closing"] or 0)
        return {
            "row": row,
            "opening": live_opening,
            "book": frozen_book,
            "counted": row["counted"],
            "difference": row["difference"],
            "frozen": True,
            "changed_after_close": abs(live_book - frozen_book) > 0.5,
            "incoming": incoming,
            "outgoing": outgoing,
        }
    if previous:
        opening = float(previous["counted"])
    elif row and row["opening"] is not None:
        opening = float(row["opening"])
    else:
        opening = None
    book = None if opening is None else opening + incoming - outgoing
    counted = row["counted"] if row else None
    difference = None if book is None or counted is None else float(counted) - book
    return {
        "row": row,
        "opening": opening,
        "book": book,
        "counted": counted,
        "difference": difference,
        "frozen": False,
        "changed_after_close": False,
        "incoming": incoming,
        "outgoing": outgoing,
    }


def _money_totals(conn, date_to=None):
    totals = {group: {"in": 0.0, "out": 0.0} for group in MONEY_GROUPS}
    for line in _auto_lines(conn):
        if date_to and line["date"] > date_to:
            continue
        totals[line["group"]][line["direction"]] += line["amount"]
    for line in _manual_money_lines(conn):
        if date_to and line["date"] > date_to:
            continue
        totals[line["group"]][line["direction"]] += line["amount"]
    for row in conn.execute("SELECT * FROM cashbox_entries").fetchall():
        if date_to and row["entry_date"] > date_to:
            continue
        amount = float(row["amount"])
        if row["kind"] == "topup":
            totals["cash"]["out"] += amount
            destination = row["destination"] or "digital"
            if destination in totals:
                totals[destination]["in"] += amount
        else:
            totals["cash"][row["direction"]] += amount
    return totals


def get_money_flow(day):
    day_value = str(day or "").strip()
    try:
        parsed_day = date.fromisoformat(day_value)
    except ValueError:
        raise ValueError("Money-flow date must use YYYY-MM-DD format.") from None
    if parsed_day.isoformat() != day_value:
        raise ValueError("Money-flow date must use YYYY-MM-DD format.")
    _ensure_schema()
    conn = _connection()
    try:
        lines = _auto_lines(conn, day_value) + _manual_money_lines(conn, day_value)
        lines.extend(
            line for line in _cashbox_lines(conn, day_value)
            if line["source"] == "cashbox"
        )
        totals = {group: {"in": 0.0, "out": 0.0} for group in MONEY_GROUPS}
        for line in lines:
            totals[line["group"]][line["direction"]] += line["amount"]
        return totals
    finally:
        conn.close()


def _openings(conn):
    result = {group: 0.0 for group in MONEY_GROUPS}
    for row in conn.execute("SELECT group_key, amount FROM money_opening_balances"):
        result[row["group_key"]] = float(row["amount"] or 0)
    return result


@bp.route("/money")
def money_page():
    day = _valid_date(request.args.get("d"), date.today().isoformat())
    conn = _connection()
    try:
        totals = _money_totals(conn, day)
        openings = _openings(conn)
        lines = _auto_lines(conn, day) + _manual_money_lines(conn, day)
        lines.extend(
            line for line in _cashbox_lines(conn, day)
            if line["source"] == "cashbox"
        )
        lines.sort(key=lambda line: (line["date"], line["source_id"]), reverse=True)
        balances = {
            group: openings[group] + totals[group]["in"] - totals[group]["out"]
            for group in MONEY_GROUPS
        }
        return render_template(
            "admin_money.html",
            day=day,
            lines=lines,
            balances=balances,
            openings=openings,
            today=date.today().isoformat(),
            is_owner=_is_owner(),
        )
    finally:
        conn.close()


@bp.route("/money/entry", methods=["POST"])
def money_entry_add():
    day = _valid_date(request.form.get("entry_date"))
    if day is None:
        flash("Enter a valid date in YYYY-MM-DD format.", "danger")
        return redirect(url_for("cashbook.money_page"))
    group = str(request.form.get("group_key") or "cash").strip()
    direction = str(request.form.get("direction") or "in").strip()
    if group not in MONEY_GROUPS or direction not in {"in", "out"}:
        flash("Choose a valid account and direction.", "danger")
        return redirect(url_for("cashbook.money_page", d=day))
    try:
        amount = _amount(request.form.get("amount"))
        if amount <= 0:
            raise ValueError("Amount must be greater than zero.")
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("cashbook.money_page", d=day))
    note = str(request.form.get("note") or "").strip()
    if len(note) > 500:
        flash("Note must be 500 characters or fewer.", "danger")
        return redirect(url_for("cashbook.money_page", d=day))
    conn = _connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if group == "cash":
            cashbox_day = _cashbox_day(conn, day)
            if cashbox_day and cashbox_day["status"] != "open":
                flash("Cash movements cannot be changed after counting.", "danger")
                return redirect(url_for("cashbook.money_page", d=day))
            pending_previous = _pending_prior_day(conn, day)
            if pending_previous:
                flash(
                    f"Close cashbox day {pending_previous['cash_date']} before adding another day's cash.",
                    "danger",
                )
                return redirect(url_for("cashbook.money_page", d=day))
        conn.execute(
            """
            INSERT INTO money_entries
                (entry_date, group_key, direction, amount, note, actor)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (day, group, direction, amount, note, _actor()),
        )
        _audit(conn, "money_entry_added", f"{day}: {group} {direction} {amount:.2f} Ks")
        conn.commit()
    finally:
        conn.close()
    flash("Money movement recorded.", "success")
    return redirect(url_for("cashbook.money_page", d=day))


@bp.route("/money/entry/<int:entry_id>/delete", methods=["POST"])
def money_entry_delete(entry_id):
    conn = _connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT entry_date, amount, group_key FROM money_entries WHERE id=?",
            (entry_id,),
        ).fetchone()
        if row is None:
            abort(404)
        if row["group_key"] == "cash":
            cashbox_day = _cashbox_day(conn, row["entry_date"])
            if cashbox_day and cashbox_day["status"] != "open":
                flash("Cash movements cannot be changed after counting.", "danger")
                return redirect(url_for("cashbook.money_page", d=row["entry_date"]))
            pending_previous = _pending_prior_day(conn, row["entry_date"])
            if pending_previous:
                flash(
                    f"Close cashbox day {pending_previous['cash_date']} before changing another day's cash.",
                    "danger",
                )
                return redirect(url_for("cashbook.money_page", d=row["entry_date"]))
        conn.execute("DELETE FROM money_entries WHERE id=?", (entry_id,))
        _audit(conn, "money_entry_deleted", f"{row['entry_date']}: {row['group_key']} {row['amount']:.2f} Ks")
        conn.commit()
        day = row["entry_date"]
    finally:
        conn.close()
    flash("Money movement removed.", "success")
    return redirect(url_for("cashbook.money_page", d=day))


@bp.route("/money/opening", methods=["POST"])
def money_opening_set():
    if not _is_owner():
        abort(403)
    conn = _connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for group in MONEY_GROUPS:
            try:
                amount = _amount(request.form.get(f"opening_{group}", 0))
                if amount < 0:
                    raise ValueError("Opening balances must not be negative.")
            except ValueError as exc:
                flash(str(exc), "danger")
                return redirect(url_for("cashbook.money_page"))
            conn.execute(
                """
                INSERT INTO money_opening_balances (group_key, amount, updated_by)
                VALUES (?, ?, ?)
                ON CONFLICT(group_key) DO UPDATE SET
                    amount=excluded.amount,
                    updated_by=excluded.updated_by,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (group, amount, _actor()),
            )
        _audit(conn, "money_openings_updated", "Opening account balances updated.")
        conn.commit()
    finally:
        conn.close()
    flash("Opening balances saved.", "success")
    return redirect(url_for("cashbook.money_page"))


@bp.route("/cashbox")
def cashbox_list():
    month = str(request.args.get("m") or date.today().strftime("%Y-%m")).strip()
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        month = date.today().strftime("%Y-%m")
    conn = _connection()
    try:
        rows = conn.execute(
            "SELECT * FROM cashbox_days WHERE substr(cash_date,1,7)=? ORDER BY cash_date DESC",
            (month,),
        ).fetchall()
        summaries = []
        total_in = total_out = 0.0
        for row in rows:
            figures = _cashbox_figures(conn, row["cash_date"], row)
            total_in += figures["incoming"]
            total_out += figures["outgoing"]
            summaries.append({"row": row, "figures": figures})
        return render_template(
            "admin_cashbox.html",
            month=month,
            summaries=summaries,
            total_in=total_in,
            total_out=total_out,
        )
    finally:
        conn.close()


@bp.route("/cashbox/<cash_date>")
def cashbox_day(cash_date):
    cash_date = _route_date(cash_date)
    conn = _connection()
    try:
        row = _cashbox_day(conn, cash_date)
        figures = _cashbox_figures(conn, cash_date, row)
        if row is None:
            row = _cashbox_day(conn, cash_date, create=True)
            figures = _cashbox_figures(conn, cash_date, row)
        previous = _last_counted(conn, cash_date)
        pending_previous = _pending_prior_day(conn, cash_date)
        entries = conn.execute(
            "SELECT * FROM cashbox_entries WHERE entry_date=? ORDER BY id DESC",
            (cash_date,),
        ).fetchall()
        return render_template(
            "admin_cashbox_day.html",
            day=cash_date,
            row=row,
            figures=figures,
            previous=previous,
            pending_previous=pending_previous,
            auto_lines=[
                line for line in _cashbox_lines(conn, cash_date)
                if line["source"] != "cashbox"
            ],
            entries=entries,
            denominations=DENOMINATIONS,
            today=date.today().isoformat(),
            can_verify=True,
        )
    finally:
        conn.close()


@bp.route("/cashbox/<cash_date>/opening", methods=["POST"])
def cashbox_opening_set(cash_date):
    cash_date = _route_date(cash_date)
    conn = _connection()
    try:
        row = _cashbox_day(conn, cash_date, create=True)
        conn.execute("BEGIN IMMEDIATE")
        row = _cashbox_day(conn, cash_date)
        if row["status"] != "open":
            raise ValueError("Opening cash can only be changed before counting.")
        pending_previous = _pending_prior_day(conn, cash_date)
        if pending_previous:
            raise ValueError(
                f"Close cashbox day {pending_previous['cash_date']} before opening another day."
            )
        if _last_counted(conn, cash_date):
            raise ValueError("Opening cash is carried forward from the previous closed day.")
        denom_json, total = _denominations(request.form, "denom_")
        if denom_json is None and request.form.get("amount", "") == "":
            raise ValueError("Enter opening cash or denomination counts.")
        amount = total if denom_json is not None else _amount(request.form.get("amount"))
        if amount < 0:
            raise ValueError("Opening cash must not be negative.")
        conn.execute(
            "UPDATE cashbox_days SET opening=?, opening_denom=? WHERE cash_date=?",
            (amount, denom_json, cash_date),
        )
        _audit(conn, "cashbox_opening_set", f"{cash_date}: {amount:.2f} Ks")
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    else:
        flash("Opening cash saved.", "success")
    finally:
        conn.close()
    return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))


@bp.route("/cashbox/<cash_date>/entry", methods=["POST"])
def cashbox_entry_add(cash_date):
    cash_date = _route_date(cash_date)
    kind = str(request.form.get("kind") or "manual")
    direction = str(request.form.get("direction") or "in")
    destination = str(request.form.get("destination") or "")
    if kind not in {"manual", "topup", "adjust"}:
        flash("Choose a valid cashbox entry type.", "danger")
        return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))
    if kind == "topup":
        direction = "out"
        if destination not in {"digital", "bank"}:
            flash("Choose a valid transfer destination.", "danger")
            return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))
    elif direction not in {"in", "out"}:
        flash("Choose a valid cash direction.", "danger")
        return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))
    else:
        destination = ""
    try:
        amount = _amount(request.form.get("amount"))
        if amount <= 0:
            raise ValueError("Amount must be greater than zero.")
        denom_json, denom_total = _denominations(request.form, "entry_denom_")
        if denom_json is not None and abs(denom_total - amount) > 0.009:
            raise ValueError("Denomination total must match the entry amount.")
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))
    note = str(request.form.get("note") or "").strip()
    if len(note) > 500:
        flash("Note must be 500 characters or fewer.", "danger")
        return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))
    conn = _connection()
    try:
        row = _cashbox_day(conn, cash_date, create=True)
        conn.execute("BEGIN IMMEDIATE")
        row = _cashbox_day(conn, cash_date)
        if row["status"] != "open":
            raise ValueError("Cashbox entries can only be changed before counting.")
        pending_previous = _pending_prior_day(conn, cash_date)
        if pending_previous:
            raise ValueError(
                f"Close cashbox day {pending_previous['cash_date']} before adding another day's cash."
            )
        conn.execute(
            """
            INSERT INTO cashbox_entries
                (entry_date, kind, direction, destination, amount,
                 denomination_json, note, actor)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cash_date, kind, direction, destination or None, amount,
                denom_json, note, _actor(),
            ),
        )
        _audit(conn, "cashbox_entry_added", f"{cash_date}: {kind} {direction} {amount:.2f} Ks")
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    else:
        flash("Cashbox entry recorded.", "success")
    finally:
        conn.close()
    return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))


@bp.route("/cashbox/entry/<int:entry_id>/delete", methods=["POST"])
def cashbox_entry_delete(entry_id):
    conn = _connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM cashbox_entries WHERE id=?", (entry_id,)
        ).fetchone()
        if row is None:
            abort(404)
        day = row["entry_date"]
        state = _cashbox_day(conn, day)
        if state and state["status"] != "open":
            raise ValueError("Cashbox entries can only be changed before counting.")
        pending_previous = _pending_prior_day(conn, day)
        if pending_previous:
            raise ValueError(
                f"Close cashbox day {pending_previous['cash_date']} before changing another day's cash."
            )
        conn.execute("DELETE FROM cashbox_entries WHERE id=?", (entry_id,))
        _audit(conn, "cashbox_entry_deleted", f"{day}: {row['amount']:.2f} Ks")
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    else:
        flash("Cashbox entry removed.", "success")
    finally:
        conn.close()
    return redirect(url_for("cashbook.cashbox_day", cash_date=day))


@bp.route("/cashbox/<cash_date>/count", methods=["POST"])
def cashbox_count(cash_date):
    cash_date = _route_date(cash_date)
    conn = _connection()
    try:
        row = _cashbox_day(conn, cash_date, create=True)
        conn.execute("BEGIN IMMEDIATE")
        row = _cashbox_day(conn, cash_date)
        if row["status"] == "closed":
            raise ValueError("Closed cashbox days cannot be changed.")
        pending_previous = _pending_prior_day(conn, cash_date)
        if pending_previous:
            raise ValueError(
                f"Close cashbox day {pending_previous['cash_date']} before counting another day."
            )
        figures = _cashbox_figures(conn, cash_date, row)
        if figures["opening"] is None:
            raise ValueError("Set the first-day opening cash before counting.")
        denom_json, total = _denominations(request.form, "count_denom_")
        if denom_json is None and request.form.get("amount", "") == "":
            raise ValueError("Enter counted cash or denomination counts.")
        amount = total if denom_json is not None else _amount(request.form.get("amount"))
        if amount < 0:
            raise ValueError("Counted cash must not be negative.")
        difference = round(amount - figures["book"], 2)
        reason = str(request.form.get("difference_reason") or "").strip()
        if abs(difference) > 0.5 and not reason:
            raise ValueError("Explain any cash difference greater than 0.50 Ks.")
        if len(reason) > 500:
            raise ValueError("Difference reason must be 500 characters or fewer.")
        conn.execute(
            """
            UPDATE cashbox_days
            SET opening=?, book_closing=?, counted=?, counted_denom=?,
                difference=?, difference_reason=?,
                counted_by=?, status='counted'
            WHERE cash_date=?
            """,
            (
                figures["opening"], figures["book"], amount, denom_json,
                difference, reason,
                _actor(), cash_date,
            ),
        )
        _audit(conn, "cashbox_counted", f"{cash_date}: counted {amount:.2f} Ks; difference {difference:.2f} Ks")
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    else:
        flash("Count saved; a different staff member must verify it.", "success")
    finally:
        conn.close()
    return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))


@bp.route("/cashbox/<cash_date>/verify", methods=["POST"])
def cashbox_verify(cash_date):
    cash_date = _route_date(cash_date)
    conn = _connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = _cashbox_day(conn, cash_date)
        if not row or row["status"] != "counted":
            raise ValueError("Count the cashbox before verifying it.")
        if row["counted_by"] == _actor():
            raise ValueError("The verifier must be a different staff member.")
        figures = _cashbox_figures(conn, cash_date, row)
        if abs(float(row["book_closing"] or 0) - figures["book"]) > 0.009:
            raise ValueError("Cash movements changed since the count. Count again before closing.")
        conn.execute(
            """
            UPDATE cashbox_days
            SET status='closed', verified_by=?, verified_at=CURRENT_TIMESTAMP,
                book_closing=?, difference=?
            WHERE cash_date=? AND status='counted'
            """,
            (_actor(), figures["book"], figures["difference"], cash_date),
        )
        _audit(conn, "cashbox_closed", f"{cash_date}: verified and closed.")
        conn.commit()
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    else:
        flash("Cashbox day closed.", "success")
    finally:
        conn.close()
    return redirect(url_for("cashbook.cashbox_day", cash_date=cash_date))
