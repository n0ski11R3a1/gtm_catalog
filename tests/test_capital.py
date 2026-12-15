from datetime import date, timedelta

from werkzeug.security import generate_password_hash

import db
from app import app


def _authenticated_client(username="finance.admin"):
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = username
    return client


def _loan_form(start_date, **overrides):
    data = {
        "person": "Test counterparty",
        "source_type": "person",
        "principal": "1000",
        "rate_pct": "10",
        "rate_period": "month",
        "start_date": start_date,
        "due_date": "",
        "payment_method": "cash",
        "note": "",
    }
    data.update(overrides)
    return data


def _capital_form(entry_date, **overrides):
    data = {
        "entry_date": entry_date,
        "amount": "1000",
        "kind": "own",
        "person": "Owner",
        "reason": "Working capital",
        "payment_method": "cash",
        "note": "",
    }
    data.update(overrides)
    return data


def test_capital_records_are_audited_and_appear_in_cashbook(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "capital-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = _authenticated_client()

    page = client.get("/admin/capital")
    assert page.status_code == 200
    response = client.post(
        "/admin/capital",
        data=_capital_form(date.today().isoformat(), amount="1500"),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Capital contribution recorded." in response.data
    assert b"Working capital" in response.data

    conn = db.get_db_connection()
    try:
        capital = conn.execute(
            "SELECT * FROM capital_contributions"
        ).fetchone()
        audit = conn.execute(
            "SELECT * FROM capital_audit_log WHERE entity_type='capital'"
        ).fetchone()
    finally:
        conn.close()
    assert capital["amount"] == 1500
    assert capital["created_by"] == "finance.admin"
    assert audit["actor"] == "finance.admin"
    assert audit["action"] == "created"

    money_page = client.get("/admin/money")
    assert money_page.status_code == 200
    assert b"Capital \xc2\xb7 Working capital" in money_page.data


def test_capital_and_loan_forms_reject_invalid_dates_and_amounts(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "capital-validation.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = _authenticated_client()

    future = (date.today() + timedelta(days=1)).isoformat()
    response = client.post(
        "/admin/capital",
        data=_capital_form(future),
        follow_redirects=True,
    )
    assert b"Date cannot be in the future." in response.data
    response = client.post(
        "/admin/capital",
        data=_capital_form(date.today().isoformat(), amount="nan"),
        follow_redirects=True,
    )
    assert b"Amount must be greater than zero." in response.data

    response = client.post(
        "/admin/capital/receivables",
        data=_loan_form(future),
        follow_redirects=True,
    )
    assert b"Start date cannot be in the future." in response.data
    conn = db.get_db_connection()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM capital_contributions"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM finance_loans"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_payable_link_prevents_duplicate_capital_cash_movement(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "capital-link.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = _authenticated_client()
    today = date.today().isoformat()

    client.post(
        "/admin/capital",
        data=_capital_form(today, amount="2500", payment_method="bank"),
    )
    conn = db.get_db_connection()
    try:
        capital_id = conn.execute(
            "SELECT id FROM capital_contributions"
        ).fetchone()["id"]
    finally:
        conn.close()

    response = client.post(
        "/admin/capital/payables",
        data=_loan_form(
            today,
            person="Community lender",
            principal="2500",
            payment_method="bank",
            source_type="share",
            capital_id=str(capital_id),
        ),
    )
    assert response.status_code == 302
    conn = db.get_db_connection()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM finance_loans"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM capital_cashbook_entries"
        ).fetchone()[0] == 1
    finally:
        conn.close()

    response = client.post(
        "/admin/capital/payables",
        data=_loan_form(
            today,
            principal="2501",
            payment_method="bank",
            capital_id=str(capital_id),
        ),
        follow_redirects=True,
    )
    assert b"must match the capital record" in response.data
    conn = db.get_db_connection()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM finance_loans"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM capital_cashbook_entries"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_loan_interest_repayment_limits_and_finance_audit(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "capital-repayments.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = _authenticated_client()
    today = date.today()
    start = (today - timedelta(days=30)).isoformat()

    response = client.post(
        "/admin/capital/receivables",
        data=_loan_form(start, payment_method="digital"),
    )
    assert response.status_code == 302
    loan_id = int(response.headers["Location"].rsplit("/", 1)[-1])
    detail = client.get(f"/admin/capital/loans/{loan_id}")
    assert detail.status_code == 200

    response = client.post(
        f"/admin/capital/loans/{loan_id}",
        data={
            "action": "repay",
            "payment_date": today.isoformat(),
            "principal_amount": "200",
            "interest_amount": "10",
            "payment_method": "digital",
            "note": "First instalment",
        },
    )
    assert response.status_code == 302
    detail = client.get(f"/admin/capital/loans/{loan_id}")
    assert b"800.00 Ks" in detail.data
    assert b"10.00 Ks" in detail.data
    finance_page = client.get(
        f"/admin/finance?from={today.isoformat()}&to={today.isoformat()}"
    )
    assert finance_page.status_code == 200
    assert b"Interest received" in finance_page.data
    assert b"10.00" in finance_page.data

    invalid = client.post(
        f"/admin/capital/loans/{loan_id}",
        data={
            "action": "repay",
            "payment_date": today.isoformat(),
            "principal_amount": "900",
            "interest_amount": "0",
            "payment_method": "cash",
        },
        follow_redirects=True,
    )
    assert b"cannot exceed the outstanding principal" in invalid.data

    locked = client.post(
        f"/admin/capital/loans/{loan_id}",
        data={
            "action": "edit",
            **_loan_form(
                start,
                principal="1000",
                rate_pct="12",
                payment_method="digital",
            ),
        },
        follow_redirects=True,
    )
    assert b"cannot be changed after repayments" in locked.data

    conn = db.get_db_connection()
    try:
        payment = conn.execute(
            "SELECT * FROM finance_loan_payments WHERE loan_id=?", (loan_id,)
        ).fetchone()
        audit_actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM capital_audit_log "
                "WHERE entity_type='loan' AND entity_id=? ORDER BY id",
                (loan_id,),
            ).fetchall()
        ]
        flow_count = conn.execute(
            "SELECT COUNT(*) FROM capital_cashbook_entries"
        ).fetchone()[0]
    finally:
        conn.close()
    assert payment["created_by"] == "finance.admin"
    assert audit_actions == ["created", "repayment_recorded"]
    assert flow_count == 2


def test_linked_capital_and_loan_history_cannot_be_deleted(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "capital-delete.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = _authenticated_client()
    today = date.today().isoformat()
    client.post("/admin/capital", data=_capital_form(today))
    conn = db.get_db_connection()
    try:
        capital_id = conn.execute(
            "SELECT id FROM capital_contributions"
        ).fetchone()["id"]
    finally:
        conn.close()
    client.post(
        "/admin/capital/payables",
        data=_loan_form(today, capital_id=str(capital_id)),
    )
    conn = db.get_db_connection()
    try:
        loan_id = conn.execute(
            "SELECT id FROM finance_loans"
        ).fetchone()["id"]
    finally:
        conn.close()

    blocked_capital_delete = client.post(
        f"/admin/capital/{capital_id}/delete", follow_redirects=True
    )
    assert b"linked to a payable loan" in blocked_capital_delete.data

    client.post(
        f"/admin/capital/loans/{loan_id}",
        data={
            "action": "repay",
            "payment_date": today,
            "principal_amount": "100",
            "interest_amount": "0",
            "payment_method": "cash",
        },
    )
    blocked_loan_delete = client.post(
        f"/admin/capital/loans/{loan_id}",
        data={"action": "delete"},
        follow_redirects=True,
    )
    assert b"repayment history cannot be deleted" in blocked_loan_delete.data

    conn = db.get_db_connection()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM capital_contributions WHERE id=?",
            (capital_id,),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM finance_loans WHERE id=?", (loan_id,)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM finance_loan_payments WHERE loan_id=?",
            (loan_id,),
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_finance_permission_required_for_capital_workflows(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "capital-access.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    roles = {role["name"]: role for role in db.get_staff_roles()}
    db.create_staff_user(
        "capital.sales",
        "Sales staff",
        generate_password_hash("staff-password-123"),
        roles["sales"]["id"],
        actor="owner",
    )
    finance_role_id = db.create_staff_role(
        "capital_finance",
        "Capital finance",
        ["finance.manage"],
    )
    db.create_staff_user(
        "capital.finance",
        "Finance staff",
        generate_password_hash("finance-password-123"),
        finance_role_id,
        actor="owner",
    )

    anonymous = app.test_client()
    assert anonymous.get("/admin/capital").status_code == 302
    sales = app.test_client()
    sales.post(
        "/login",
        data={"username": "capital.sales", "password": "staff-password-123"},
    )
    assert sales.get("/admin/capital").status_code == 403
    assert sales.get("/admin/capital/receivables").status_code == 403

    finance = app.test_client()
    finance.post(
        "/login",
        data={"username": "capital.finance", "password": "finance-password-123"},
    )
    assert finance.get("/admin/capital").status_code == 200
    assert finance.get("/admin/capital/payables").status_code == 200
