import math
import re
from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

import db


bp = Blueprint("capital", __name__, url_prefix="/admin")
PAYMENT_METHODS = (
    ("cash", "Cash"),
    ("digital", "Digital"),
    ("bank", "Bank"),
    ("other", "Other"),
)
CAPITAL_KINDS = (("own", "Owner capital"), ("share", "Share capital"))
LOAN_SOURCES = (
    ("person", "Person"),
    ("bank", "Bank"),
    ("microfinance", "Microfinance"),
    ("share", "Share capital"),
)
MAX_AMOUNT = 10**12


def _connection():
    conn = db.get_db_connection()
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_schema():
    conn = _connection()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS capital_contributions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_date TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount > 0),
                kind TEXT NOT NULL CHECK (kind IN ('own', 'share')),
                person TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                payment_method TEXT NOT NULL DEFAULT 'cash'
                    CHECK (payment_method IN ('cash', 'digital', 'bank', 'other')),
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_capital_contributions_date
                ON capital_contributions(entry_date, id);

            CREATE TABLE IF NOT EXISTS finance_loans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                direction TEXT NOT NULL CHECK (direction IN ('receivable', 'payable')),
                person TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'person',
                principal REAL NOT NULL CHECK (principal > 0),
                rate_pct REAL NOT NULL DEFAULT 0 CHECK (rate_pct >= 0),
                rate_period TEXT NOT NULL DEFAULT 'month'
                    CHECK (rate_period IN ('month', 'year')),
                start_date TEXT NOT NULL,
                due_date TEXT,
                capital_id INTEGER REFERENCES capital_contributions(id) ON DELETE RESTRICT,
                note TEXT NOT NULL DEFAULT '',
                payment_method TEXT NOT NULL DEFAULT 'cash'
                    CHECK (payment_method IN ('cash', 'digital', 'bank', 'other')),
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_finance_loans_direction_date
                ON finance_loans(direction, start_date, id);

            CREATE TABLE IF NOT EXISTS finance_loan_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                loan_id INTEGER NOT NULL REFERENCES finance_loans(id) ON DELETE RESTRICT,
                payment_date TEXT NOT NULL,
                principal_amount REAL NOT NULL DEFAULT 0 CHECK (principal_amount >= 0),
                interest_amount REAL NOT NULL DEFAULT 0 CHECK (interest_amount >= 0),
                payment_method TEXT NOT NULL DEFAULT 'cash'
                    CHECK (payment_method IN ('cash', 'digital', 'bank', 'other')),
                note TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_finance_loan_payments_loan_date
                ON finance_loan_payments(loan_id, payment_date, id);

            CREATE TABLE IF NOT EXISTS capital_cashbook_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                entry_date TEXT NOT NULL,
                group_key TEXT NOT NULL
                    CHECK (group_key IN ('cash', 'digital', 'bank', 'other')),
                direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
                amount REAL NOT NULL CHECK (amount > 0),
                label TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(source_type, source_id)
            );
            CREATE INDEX IF NOT EXISTS idx_capital_cashbook_date
                ON capital_cashbook_entries(entry_date, id);

            CREATE TABLE IF NOT EXISTS capital_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL DEFAULT '',
                entity_type TEXT NOT NULL,
                entity_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_capital_audit_entity
                ON capital_audit_log(entity_type, entity_id, id);
        """)
        conn.commit()
    finally:
        conn.close()


@bp.before_request
def ensure_capital_schema():
    _ensure_schema()


def _actor():
    staff_user_id = session.get("staff_user_id")
    if staff_user_id:
        user = db.get_staff_user(staff_user_id)
        if user and user["active"]:
            return str(user["username"] or user["display_name"])[:120]
    return str(session.get("admin_username") or "Staff").strip()[:120]


def _validated_date(raw, label, *, optional=False, not_future=False):
    value = str(raw or "").strip()
    if optional and not value:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"{label} must use YYYY-MM-DD format.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label} must use YYYY-MM-DD format.") from None
    if parsed.isoformat() != value:
        raise ValueError(f"{label} must use YYYY-MM-DD format.")
    if not_future and parsed > date.today():
        raise ValueError(f"{label} cannot be in the future.")
    return parsed.isoformat()


def _amount(raw, label, *, allow_zero=False):
    try:
        value = float(str(raw or "").strip().replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError(f"Enter a valid {label.lower()}.") from None
    if not math.isfinite(value) or value < 0 or (not allow_zero and value == 0):
        requirement = "zero or greater" if allow_zero else "greater than zero"
        raise ValueError(f"{label} must be {requirement}.")
    if value > MAX_AMOUNT:
        raise ValueError(f"{label} is too large.")
    value = round(value, 2)
    if value == 0 and not allow_zero:
        raise ValueError(f"{label} must be greater than zero.")
    return value


def _choice(raw, choices, label):
    value = str(raw or "").strip().lower()
    if value not in {choice[0] for choice in choices}:
        raise ValueError(f"Choose a valid {label}.")
    return value


def _text(raw, label, *, required=False, limit=500):
    value = str(raw or "").strip()
    if required and not value:
        raise ValueError(f"{label} is required.")
    if len(value) > limit:
        raise ValueError(f"{label} must be {limit} characters or fewer.")
    return value


def _audit(conn, entity_type, entity_id, action, details):
    conn.execute(
        """
        INSERT INTO capital_audit_log
            (actor, entity_type, entity_id, action, details)
        VALUES (?, ?, ?, ?, ?)
        """,
        (_actor(), entity_type, entity_id, action, details[:500]),
    )


def _cashbook_entry(
    conn, source_type, source_id, entry_date, method, direction, amount, label
):
    conn.execute(
        """
        INSERT INTO capital_cashbook_entries
            (source_type, source_id, entry_date, group_key, direction,
             amount, label, actor)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_type, source_id) DO UPDATE SET
            entry_date=excluded.entry_date,
            group_key=excluded.group_key,
            direction=excluded.direction,
            amount=excluded.amount,
            label=excluded.label,
            actor=excluded.actor
        """,
        (
            source_type,
            source_id,
            entry_date,
            method,
            direction,
            amount,
            label[:250],
            _actor(),
        ),
    )


def _delete_cashbook_entry(conn, source_type, source_id):
    conn.execute(
        "DELETE FROM capital_cashbook_entries WHERE source_type=? AND source_id=?",
        (source_type, source_id),
    )


def _loan_values(form, direction, conn, exclude_loan_id=None):
    person = _text(form.get("person"), "Name", required=True, limit=120)
    source_type = _choice(form.get("source_type", "person"), LOAN_SOURCES, "source")
    principal = _amount(form.get("principal"), "Principal")
    try:
        rate = float(str(form.get("rate_pct") or "").strip().replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("Enter a valid interest rate.") from None
    if not math.isfinite(rate) or rate < 0 or rate > 1000:
        raise ValueError("Interest rate must be between 0 and 1,000 percent.")
    rate = round(rate, 4)
    rate_period = _choice(
        form.get("rate_period", "month"),
        (("month", "Monthly"), ("year", "Yearly")),
        "interest period",
    )
    start_date = _validated_date(
        form.get("start_date"), "Start date", not_future=True
    )
    due_date = _validated_date(form.get("due_date"), "Due date", optional=True)
    if due_date and due_date < start_date:
        raise ValueError("Due date must be on or after the start date.")
    method = _choice(
        form.get("payment_method", "cash"), PAYMENT_METHODS, "payment method"
    )
    capital_id = None
    raw_capital_id = str(form.get("capital_id") or "").strip()
    if raw_capital_id:
        try:
            capital_id = int(raw_capital_id)
        except ValueError:
            raise ValueError("Choose a valid capital record.") from None
        if direction != "payable":
            raise ValueError("Only payable loans can link to a capital record.")
        capital = conn.execute(
            "SELECT * FROM capital_contributions WHERE id=?", (capital_id,)
        ).fetchone()
        if not capital:
            raise ValueError("The selected capital record no longer exists.")
        if (
            round(float(capital["amount"]), 2) != principal
            or capital["entry_date"] != start_date
            or capital["payment_method"] != method
        ):
            raise ValueError(
                "A linked payable must match the capital record's amount, date, "
                "and payment method."
            )
        duplicate = conn.execute(
            """
            SELECT id FROM finance_loans
            WHERE capital_id=? AND direction='payable' AND id != COALESCE(?, -1)
            """,
            (capital_id, exclude_loan_id),
        ).fetchone()
        if duplicate:
            raise ValueError("That capital record is already linked to a payable.")
    return {
        "direction": direction,
        "person": person,
        "source_type": source_type,
        "principal": principal,
        "rate_pct": rate,
        "rate_period": rate_period,
        "start_date": start_date,
        "due_date": due_date,
        "capital_id": capital_id,
        "note": _text(form.get("note"), "Note", limit=500),
        "payment_method": method,
    }


def _loan_calculation(conn, loan, as_of=None):
    as_of = as_of or date.today().isoformat()
    try:
        start = date.fromisoformat(loan["start_date"])
        end = date.fromisoformat(as_of)
    except (TypeError, ValueError):
        return {
            "payments": [],
            "outstanding": float(loan["principal"] or 0),
            "accrued_interest": 0.0,
            "interest_paid": 0.0,
            "principal_paid": 0.0,
            "remaining_interest": 0.0,
            "interest_credit": 0.0,
            "closed": False,
        }

    payments = conn.execute(
        """
        SELECT * FROM finance_loan_payments
        WHERE loan_id=? AND payment_date<=?
        ORDER BY payment_date, id
        """,
        (loan["id"], as_of),
    ).fetchall()
    outstanding = float(loan["principal"] or 0)
    accrued = 0.0
    previous_date = start
    payment_rows = []
    divisor = 365.0 if loan["rate_period"] == "year" else 30.0
    rate = float(loan["rate_pct"] or 0) / 100.0
    for payment in payments:
        payment_date = date.fromisoformat(payment["payment_date"])
        segment_interest = 0.0
        if payment_date > previous_date and outstanding > 0:
            segment_interest = (
                outstanding
                * rate
                * (payment_date - previous_date).days
                / divisor
            )
            accrued += segment_interest
        outstanding -= float(payment["principal_amount"] or 0)
        payment_rows.append({
            "payment": payment,
            "segment_interest": segment_interest,
            "outstanding_after": max(outstanding, 0.0),
        })
        previous_date = payment_date
    if end > previous_date and outstanding > 0:
        accrued += (
            outstanding * rate * (end - previous_date).days / divisor
        )
    interest_paid = sum(float(row["interest_amount"] or 0) for row in payments)
    principal_paid = sum(float(row["principal_amount"] or 0) for row in payments)
    remaining_interest = max(accrued - interest_paid, 0.0)
    return {
        "payments": payment_rows,
        "outstanding": max(outstanding, 0.0),
        "accrued_interest": accrued,
        "interest_paid": interest_paid,
        "principal_paid": principal_paid,
        "remaining_interest": remaining_interest,
        "interest_credit": max(interest_paid - accrued, 0.0),
        "closed": outstanding <= 0.005 and remaining_interest <= 0.005,
    }


def _list_loans(conn, direction):
    result = []
    for loan in conn.execute(
        """
        SELECT * FROM finance_loans WHERE direction=?
        ORDER BY start_date DESC, id DESC
        """,
        (direction,),
    ).fetchall():
        result.append({
            "loan": loan,
            "calculation": _loan_calculation(conn, loan),
        })
    return result


def get_interest_summary(start_date, end_date):
    _ensure_schema()
    conn = _connection()
    try:
        rows = conn.execute(
            """
            SELECT l.direction, COALESCE(SUM(p.interest_amount), 0) AS amount
            FROM finance_loan_payments p
            JOIN finance_loans l ON l.id=p.loan_id
            WHERE p.payment_date BETWEEN ? AND ?
            GROUP BY l.direction
            """,
            (start_date, end_date),
        ).fetchall()
        totals = {"received": 0.0, "paid": 0.0}
        for row in rows:
            if row["direction"] == "receivable":
                totals["received"] = float(row["amount"] or 0)
            else:
                totals["paid"] = float(row["amount"] or 0)
        totals["net"] = totals["received"] - totals["paid"]
        return totals
    finally:
        conn.close()


@bp.route("/capital", methods=["GET", "POST"])
def capital_page():
    if request.method == "POST":
        form = request.form
        try:
            entry_date = _validated_date(
                form.get("entry_date"), "Date", not_future=True
            )
            amount = _amount(form.get("amount"), "Amount")
            kind = _choice(form.get("kind", "own"), CAPITAL_KINDS, "capital type")
            person = _text(form.get("person"), "Contributor", limit=120)
            reason = _text(form.get("reason"), "Reason", required=True, limit=250)
            note = _text(form.get("note"), "Note", limit=500)
            method = _choice(
                form.get("payment_method", "cash"), PAYMENT_METHODS, "payment method"
            )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("capital.capital_page"))

        conn = _connection()
        try:
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO capital_contributions
                        (entry_date, amount, kind, person, reason, note,
                         payment_method, created_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_date,
                        amount,
                        kind,
                        person,
                        reason,
                        note,
                        method,
                        _actor(),
                    ),
                )
                capital_id = cursor.lastrowid
                _cashbook_entry(
                    conn,
                    "capital",
                    capital_id,
                    entry_date,
                    method,
                    "in",
                    amount,
                    f"Capital · {reason}",
                )
                _audit(
                    conn,
                    "capital",
                    capital_id,
                    "created",
                    f"{kind} capital {amount:.2f} Ks — {reason}",
                )
        finally:
            conn.close()
        flash("Capital contribution recorded.", "success")
        return redirect(url_for("capital.capital_page"))

    conn = _connection()
    try:
        rows = conn.execute(
            "SELECT * FROM capital_contributions ORDER BY entry_date DESC, id DESC"
        ).fetchall()
        total = sum(float(row["amount"] or 0) for row in rows)
        return render_template(
            "admin_capital.html",
            rows=rows,
            total=total,
            today=date.today().isoformat(),
            capital_kinds=CAPITAL_KINDS,
            payment_methods=PAYMENT_METHODS,
        )
    finally:
        conn.close()


@bp.route("/capital/<int:capital_id>/delete", methods=["POST"])
def capital_delete(capital_id):
    conn = _connection()
    try:
        with conn:
            row = conn.execute(
                "SELECT * FROM capital_contributions WHERE id=?", (capital_id,)
            ).fetchone()
            if not row:
                abort(404)
            linked = conn.execute(
                "SELECT 1 FROM finance_loans WHERE capital_id=? LIMIT 1",
                (capital_id,),
            ).fetchone()
            if linked:
                flash("This capital record is linked to a payable loan.", "warning")
                return redirect(url_for("capital.capital_page"))
            _audit(
                conn,
                "capital",
                capital_id,
                "deleted",
                f"{row['amount']:.2f} Ks — {row['reason']}",
            )
            _delete_cashbook_entry(conn, "capital", capital_id)
            conn.execute(
                "DELETE FROM capital_contributions WHERE id=?", (capital_id,)
            )
    finally:
        conn.close()
    flash("Capital contribution deleted.", "success")
    return redirect(url_for("capital.capital_page"))


@bp.route(
    "/capital/receivables",
    defaults={"direction": "receivables"},
    methods=["GET", "POST"],
    endpoint="receivables_page",
)
@bp.route(
    "/capital/payables",
    defaults={"direction": "payables"},
    methods=["GET", "POST"],
    endpoint="payables_page",
)
def loans_page(direction):
    if direction not in ("receivables", "payables"):
        abort(404)
    loan_direction = "receivable" if direction == "receivables" else "payable"
    if request.method == "POST":
        conn = _connection()
        try:
            values = _loan_values(request.form, loan_direction, conn)
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO finance_loans
                        (direction, person, source_type, principal, rate_pct,
                         rate_period, start_date, due_date, capital_id, note,
                         payment_method, created_by)
                    VALUES (:direction, :person, :source_type, :principal,
                            :rate_pct, :rate_period, :start_date, :due_date,
                            :capital_id, :note, :payment_method, :created_by)
                    """,
                    {**values, "created_by": _actor()},
                )
                loan_id = cursor.lastrowid
                if values["capital_id"] is None:
                    flow_direction = "out" if loan_direction == "receivable" else "in"
                    _cashbook_entry(
                        conn,
                        "loan",
                        loan_id,
                        values["start_date"],
                        values["payment_method"],
                        flow_direction,
                        values["principal"],
                        f"{loan_direction.title()} loan · {values['person']}",
                    )
                _audit(
                    conn,
                    "loan",
                    loan_id,
                    "created",
                    f"{loan_direction} {values['person']} · "
                    f"{values['principal']:.2f} Ks",
                )
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for(f"capital.{direction}_page"))
        finally:
            conn.close()
        flash("Loan recorded.", "success")
        return redirect(url_for("capital.loan_detail", loan_id=loan_id))

    conn = _connection()
    try:
        loans = _list_loans(conn, loan_direction)
        capital_rows = (
            conn.execute(
                """
                SELECT c.* FROM capital_contributions c
                LEFT JOIN finance_loans l ON l.capital_id=c.id
                WHERE l.id IS NULL
                ORDER BY c.entry_date DESC, c.id DESC
                """
            ).fetchall()
            if loan_direction == "payable"
            else []
        )
        total_outstanding = sum(
            item["calculation"]["outstanding"] for item in loans
        )
        total_interest = sum(
            item["calculation"]["remaining_interest"] for item in loans
        )
        return render_template(
            "admin_loans.html",
            direction=loan_direction,
            loans=loans,
            capital_rows=capital_rows,
            today=date.today().isoformat(),
            payment_methods=PAYMENT_METHODS,
            loan_sources=LOAN_SOURCES,
            total_outstanding=total_outstanding,
            total_interest=total_interest,
        )
    finally:
        conn.close()


@bp.route("/capital/loans/<int:loan_id>", methods=["GET", "POST"])
def loan_detail(loan_id):
    conn = _connection()
    try:
        loan = conn.execute(
            "SELECT * FROM finance_loans WHERE id=?", (loan_id,)
        ).fetchone()
        if not loan:
            abort(404)
        if request.method == "POST":
            action = str(request.form.get("action") or "repay").strip()
            if action == "delete":
                with conn:
                    has_payments = conn.execute(
                        "SELECT 1 FROM finance_loan_payments WHERE loan_id=? LIMIT 1",
                        (loan_id,),
                    ).fetchone()
                    if has_payments:
                        flash(
                            "A loan with repayment history cannot be deleted.",
                            "warning",
                        )
                        return redirect(url_for(
                            "capital.loan_detail", loan_id=loan_id
                        ))
                    _audit(
                        conn,
                        "loan",
                        loan_id,
                        "deleted",
                        f"{loan['direction']} {loan['person']} · "
                        f"{loan['principal']:.2f} Ks",
                    )
                    _delete_cashbook_entry(conn, "loan", loan_id)
                    conn.execute(
                        "DELETE FROM finance_loans WHERE id=?", (loan_id,)
                    )
                flash("Loan deleted.", "success")
                return redirect(url_for(
                    "capital.receivables_page"
                    if loan["direction"] == "receivable"
                    else "capital.payables_page"
                ))

            if action == "edit":
                try:
                    values = _loan_values(
                        request.form,
                        loan["direction"],
                        conn,
                        exclude_loan_id=loan_id,
                    )
                    calculation = _loan_calculation(conn, loan)
                    if values["principal"] + 0.005 < calculation["principal_paid"]:
                        raise ValueError(
                            "Principal cannot be less than the amount already repaid."
                        )
                    payments_exist = bool(calculation["payments"])
                    protected = (
                        "person",
                        "source_type",
                        "principal",
                        "rate_pct",
                        "rate_period",
                        "start_date",
                        "capital_id",
                        "payment_method",
                    )
                    if payments_exist and any(
                        values[key] != loan[key] for key in protected
                    ):
                        raise ValueError(
                            "Loan terms cannot be changed after repayments; "
                            "only the due date and note can be edited."
                        )
                except ValueError as exc:
                    flash(str(exc), "danger")
                    return redirect(url_for(
                        "capital.loan_detail", loan_id=loan_id
                    ))
                with conn:
                    conn.execute(
                        """
                        UPDATE finance_loans
                        SET person=?, source_type=?, principal=?, rate_pct=?,
                            rate_period=?, start_date=?, due_date=?, capital_id=?,
                            note=?, payment_method=?
                        WHERE id=?
                        """,
                        (
                            values["person"],
                            values["source_type"],
                            values["principal"],
                            values["rate_pct"],
                            values["rate_period"],
                            values["start_date"],
                            values["due_date"],
                            values["capital_id"],
                            values["note"],
                            values["payment_method"],
                            loan_id,
                        ),
                    )
                    if values["capital_id"] is None:
                        flow_direction = (
                            "out"
                            if loan["direction"] == "receivable"
                            else "in"
                        )
                        _cashbook_entry(
                            conn,
                            "loan",
                            loan_id,
                            values["start_date"],
                            values["payment_method"],
                            flow_direction,
                            values["principal"],
                            f"{loan['direction'].title()} loan · {values['person']}",
                        )
                    else:
                        _delete_cashbook_entry(conn, "loan", loan_id)
                    _audit(
                        conn,
                        "loan",
                        loan_id,
                        "updated",
                        f"Updated terms for {values['person']}.",
                    )
                flash("Loan details updated.", "success")
                return redirect(url_for(
                    "capital.loan_detail", loan_id=loan_id
                ))

            if action == "delete_repayment":
                payment_id = request.form.get("payment_id", type=int)
                latest = conn.execute(
                    """
                    SELECT id FROM finance_loan_payments
                    WHERE loan_id=? ORDER BY payment_date DESC, id DESC LIMIT 1
                    """,
                    (loan_id,),
                ).fetchone()
                if not latest or latest["id"] != payment_id:
                    flash(
                        "Only the most recent repayment can be removed, "
                        "so interest history remains chronological.",
                        "warning",
                    )
                    return redirect(url_for(
                        "capital.loan_detail", loan_id=loan_id
                    ))
                payment = conn.execute(
                    """
                    SELECT * FROM finance_loan_payments
                    WHERE id=? AND loan_id=?
                    """,
                    (payment_id, loan_id),
                ).fetchone()
                with conn:
                    _audit(
                        conn,
                        "loan",
                        loan_id,
                        "repayment_deleted",
                        f"{loan['person']} · "
                        f"{payment['principal_amount'] + payment['interest_amount']:.2f} Ks",
                    )
                    _delete_cashbook_entry(conn, "payment", payment_id)
                    conn.execute(
                        "DELETE FROM finance_loan_payments WHERE id=?",
                        (payment_id,),
                    )
                flash("Repayment removed.", "success")
                return redirect(url_for(
                    "capital.loan_detail", loan_id=loan_id
                ))

            if action != "repay":
                abort(400)
            try:
                payment_date = _validated_date(
                    request.form.get("payment_date"),
                    "Payment date",
                    not_future=True,
                )
                principal_amount = _amount(
                    request.form.get("principal_amount", "0"),
                    "Principal repayment",
                    allow_zero=True,
                )
                interest_amount = _amount(
                    request.form.get("interest_amount", "0"),
                    "Interest payment",
                    allow_zero=True,
                )
                if principal_amount + interest_amount <= 0:
                    raise ValueError(
                        "A repayment must include principal or interest."
                    )
                method = _choice(
                    request.form.get("payment_method", "cash"),
                    PAYMENT_METHODS,
                    "payment method",
                )
                note = _text(request.form.get("note"), "Note", limit=500)
                if payment_date < loan["start_date"]:
                    raise ValueError("Payment date cannot be before the loan start.")
                calculation = _loan_calculation(conn, loan, as_of=payment_date)
                all_calculation = _loan_calculation(conn, loan)
                if all_calculation["payments"]:
                    last_date = all_calculation["payments"][-1]["payment"]["payment_date"]
                    if payment_date < last_date:
                        raise ValueError(
                            "Payment date cannot be before the latest repayment."
                        )
                if (
                    principal_amount
                    > calculation["outstanding"] + 0.005
                ):
                    raise ValueError(
                        "Principal repayment cannot exceed the outstanding principal."
                    )
                if (
                    all_calculation["principal_paid"] + principal_amount
                    > float(loan["principal"]) + 0.005
                ):
                    raise ValueError(
                        "Total principal repayments cannot exceed the original principal."
                    )
                if (
                    interest_amount
                    > calculation["remaining_interest"] + 0.02
                    or all_calculation["interest_paid"] + interest_amount
                    > all_calculation["accrued_interest"] + 0.02
                ):
                    raise ValueError(
                        "Interest payment cannot exceed accrued unpaid interest."
                    )
            except ValueError as exc:
                flash(str(exc), "danger")
                return redirect(url_for(
                    "capital.loan_detail", loan_id=loan_id
                ))
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO finance_loan_payments
                        (loan_id, payment_date, principal_amount,
                         interest_amount, payment_method, note, created_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        loan_id,
                        payment_date,
                        principal_amount,
                        interest_amount,
                        method,
                        note,
                        _actor(),
                    ),
                )
                payment_id = cursor.lastrowid
                flow_direction = "in" if loan["direction"] == "receivable" else "out"
                _cashbook_entry(
                    conn,
                    "payment",
                    payment_id,
                    payment_date,
                    method,
                    flow_direction,
                    principal_amount + interest_amount,
                    f"{loan['direction'].title()} repayment · {loan['person']}",
                )
                _audit(
                    conn,
                    "loan",
                    loan_id,
                    "repayment_recorded",
                    f"{loan['person']} · "
                    f"{principal_amount + interest_amount:.2f} Ks "
                    f"(principal {principal_amount:.2f}, interest {interest_amount:.2f})",
                )
            flash("Repayment recorded.", "success")
            return redirect(url_for("capital.loan_detail", loan_id=loan_id))

        calculation = _loan_calculation(conn, loan)
        capital_rows = (
            conn.execute(
                """
                SELECT c.* FROM capital_contributions c
                LEFT JOIN finance_loans l
                    ON l.capital_id=c.id AND l.id != ?
                WHERE (l.id IS NULL OR c.id=?)
                ORDER BY c.entry_date DESC, c.id DESC
                """,
                (loan_id, loan["capital_id"] or 0),
            ).fetchall()
            if loan["direction"] == "payable"
            else []
        )
        payments = calculation["payments"]
        return render_template(
            "admin_loan_detail.html",
            loan=loan,
            calculation=calculation,
            capital_rows=capital_rows,
            latest_payment_id=(
                payments[-1]["payment"]["id"] if payments else None
            ),
            today=date.today().isoformat(),
            payment_methods=PAYMENT_METHODS,
            loan_sources=LOAN_SOURCES,
        )
    finally:
        conn.close()
