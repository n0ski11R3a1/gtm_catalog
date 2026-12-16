from datetime import date
from io import BytesIO

import db
from app import app
from openpyxl import load_workbook
from werkzeug.security import generate_password_hash


def _snapshot_database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "snapshot.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()


def _add_stock_product(product_id, name, location_id):
    product_pk = db.add_product({
        "product_id": product_id,
        "product_name": name,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "category": "Snapshot",
        "status": "In Stock",
    })
    conn = db.get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO stock_balances(product_pk, location_id, quantity)
            VALUES (?, ?, 7)
            """,
            (product_pk, location_id),
        )
        conn.commit()
    finally:
        conn.close()
    return product_pk


def _workbook(response):
    return load_workbook(BytesIO(response.data), read_only=True, data_only=True)


def test_daily_snapshot_exports_finance_sheets_and_rejects_bad_dates(
    tmp_path, monkeypatch
):
    _snapshot_database(tmp_path, monkeypatch)
    product_pk = db.add_product({
        "product_id": "GTM - SNAPSHOT-PAY",
        "product_name": "Settlement payment product",
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "actual_base": 60,
        "category": "Snapshot",
        "status": "In Stock",
    })
    purchase_order_id = db.create_purchase_order(
        "Snapshot Supplier",
        [{"product_pk": product_pk, "quantity": 1, "unit_cost": 60}],
    )
    db.add_rep("T-SNAPSHOT", "Snapshot Rep")
    rep_id = db.get_all_reps()[0]["id"]
    order_id, _retail, _wholesale = db.create_order(
        "Snapshot Rep",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Snapshot outlet",
    )
    conn = db.get_db_connection()
    conn.execute(
        """
        INSERT INTO delivery_attempts
            (order_id, rep_id, client_attempt_id, result, latitude, longitude)
        VALUES (?, ?, 'snapshot-gps-attempt', 'delivered', 16.8, 96.1)
        """,
        (order_id, rep_id),
    )
    cursor = conn.execute(
        """
        INSERT INTO supplier_settlements
            (settlement_code, purchase_order_id, status, final_amount)
        VALUES ('SET-SNAPSHOT', ?, 'confirmed', 60)
        """,
        (purchase_order_id,),
    )
    conn.execute(
        """
        INSERT INTO supplier_settlement_payments
            (settlement_id, payment_date, amount_ks, method, reference, paid_by,
             submission_token)
        VALUES (?, ?, 20, 'cash', 'PAY-SNAPSHOT', 'finance', 'daily-snapshot-payment')
        """,
        (cursor.lastrowid, date.today().isoformat()),
    )
    conn.commit()
    conn.close()
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "snapshot.owner"

    page = client.get("/admin/daily-file")
    assert page.status_code == 200
    response = client.get(f"/admin/daily-file?date={date.today()}&download=1")
    assert response.status_code == 200
    assert response.mimetype == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    workbook = _workbook(response)
    assert workbook.sheetnames == [
        "Summary",
        "Orders",
        "Deliveries",
        "Payments",
        "Purchase receipts",
        "Current stock",
        "Purchase requests",
        "Expenses",
        "Cashbox",
        "Outstanding",
    ]
    payment_rows = list(workbook["Payments"].values)
    assert any("Settlement SET-SNAPSHOT" in row for row in payment_rows)
    delivery_rows = list(workbook["Deliveries"].values)
    assert any("Yes" in row for row in delivery_rows)
    workbook_text = [
        str(value)
        for sheet in workbook.worksheets
        for row in sheet.values
        for value in row
        if value is not None
    ]
    assert "16.8" not in workbook_text
    assert "96.1" not in workbook_text
    assert client.get("/admin/daily-file?date=not-a-date&download=1").status_code == 400
    assert app.test_client().get("/admin/daily-file").status_code == 302


def test_daily_snapshot_scopes_inventory_export_to_assigned_locations(
    tmp_path, monkeypatch
):
    _snapshot_database(tmp_path, monkeypatch)
    branch_id = db.create_stock_location("Branch warehouse", actor="owner")
    other_id = db.create_stock_location("Other warehouse", actor="owner")
    _add_stock_product("GTM - SNAPSHOT-A", "Branch stock item", branch_id)
    _add_stock_product("GTM - SNAPSHOT-B", "Other stock item", other_id)

    role_id = db.create_staff_role(
        "snapshot_operator",
        "Snapshot operator",
        ["admin.access", "inventory.manage"],
    )
    staff_user_id = db.create_staff_user(
        "snapshot.user",
        "Snapshot User",
        generate_password_hash("snapshot-password-123"),
        role_id,
        actor="owner",
    )
    db.set_staff_user_stock_locations(staff_user_id, [branch_id])

    client = app.test_client()
    assert client.post(
        "/login",
        data={"username": "snapshot.user", "password": "snapshot-password-123"},
    ).status_code == 302
    response = client.get(
        f"/admin/daily-file?date={date.today()}&download=1"
    )
    assert response.status_code == 200
    workbook = _workbook(response)
    assert workbook.sheetnames == [
        "Summary",
        "Orders",
        "Deliveries",
        "Purchase receipts",
        "Current stock",
        "Purchase requests",
        "Outstanding",
    ]
    stock_rows = list(workbook["Current stock"].values)
    assert any("Branch stock item" in row for row in stock_rows)
    assert not any("Other stock item" in row for row in stock_rows)
