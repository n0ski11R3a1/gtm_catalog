from datetime import date

import db
from app import app


def test_guided_ask_answers_from_current_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "ask-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = app.test_client()

    assert client.get("/admin/ask").status_code == 302
    with client.session_transaction() as session:
        session["admin"] = True

    today = client.get("/admin/ask?q=today_sales")
    assert today.status_code == 200
    assert b"Submitted orders: 0" in today.data
    assert b"Open sales report" in today.data

    margin = client.get("/admin/ask?q=month_profit")
    assert margin.status_code == 200
    assert b"Month-to-date estimated margin" in margin.data
    assert b"historical cost accounting" in margin.data

    pending = client.get("/admin/ask?q=pending_checks")
    assert pending.status_code == 200
    assert b"No purchase reviews, return checks, or cash handovers are pending." in pending.data

    flow = client.get("/admin/ask?q=money_flow")
    assert flow.status_code == 200
    assert b"Today&#39;s money in and out" in flow.data
    assert "Cash · in 0.00 Ks · out 0.00 Ks".encode() in flow.data

    risk = client.get("/admin/ask?q=risk_list")
    assert risk.status_code == 200
    assert b"No open orders currently meet the at-risk criteria." in risk.data

    quiet = client.get("/admin/ask?q=quiet_outlets")
    assert quiet.status_code == 200
    assert b"No registered outlet with an order is 30 or more days quiet." in quiet.data

    reorder = client.get("/admin/ask?q=to_buy")
    assert reorder.status_code == 200
    assert b"Current open-order demand is covered by stock and incoming purchase requests." in reorder.data

    unknown = client.get("/admin/ask?q=not-a-question")
    assert unknown.status_code == 200
    assert b"Choose one of the available questions above." in unknown.data


def test_guided_ask_product_answers_use_market_notes_without_changing_prices(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "ask-products.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_product({
        "product_id": "GTM - 9100",
        "product_name": "Advisor Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "base_price": 70,
        "actual_base": 60,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "Test Supplier",
        "has_image": False,
    })
    product = db.get_all_products(catalog_only=True)[0]
    product_pk = product["id"]
    today = date.today().isoformat()
    db.add_market_price_note(
        product_pk, "Test market", "sell", 120, today, source="Test source"
    )
    db.add_market_price_note(
        product_pk, "Test market", "buy", 75, today, source="Test source"
    )
    conn = db.get_db_connection()
    try:
        generation = conn.execute(
            "SELECT generation FROM products WHERE id=?", (product_pk,)
        ).fetchone()["generation"]
        for code, supplier, cost, status in (
            ("PO-TEST-A", "Supplier A", 50, "received"),
            ("PO-TEST-B", "Supplier B", 40, "received"),
            ("PO-TEST-C", "Cancelled Supplier", 30, "cancelled"),
        ):
            purchase_id = conn.execute(
                """
                INSERT INTO purchase_orders
                    (order_code, supplier, order_date, status)
                VALUES (?, ?, ?, ?)
                """,
                (code, supplier, today, status),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO purchase_order_items
                    (purchase_order_id, product_pk, product_id, product_name,
                     generation, ordered_quantity, unit_cost)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    purchase_id,
                    product_pk,
                    product["Product ID"],
                    product["Product Name"],
                    generation,
                    cost,
                ),
            )
        conn.commit()
    finally:
        conn.close()

    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True

    comparison = client.get(
        f"/admin/ask?q=market_compare&product_pk={product_pk}"
    )
    assert comparison.status_code == 200
    assert b"Product market comparison" in comparison.data
    assert b"Retail is 20.00 Ks below or equal to the observed market." in comparison.data
    assert b"Observed buy price is 15.00 Ks above current Actual Base." in comparison.data

    guide = client.get(f"/admin/ask?q=price_guide&product_pk={product_pk}")
    assert guide.status_code == 200
    assert b"Indicative price context" in guide.data
    assert b"never update the catalog price" in guide.data
    assert db.get_product(product_pk)["Retail"] == 100

    suppliers = client.get(
        f"/admin/ask?q=cheap_supplier&product_pk={product_pk}"
    )
    assert suppliers.status_code == 200
    assert b"Supplier B" in suppliers.data
    assert b"40.00 Ks" in suppliers.data
    assert b"Cancelled Supplier" not in suppliers.data


def test_quiet_outlets_uses_non_cancelled_order_dates_and_threshold(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "quiet-outlets.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    quiet_id = db.create_outlet("Quiet outlet")
    recent_id = db.create_outlet("Recent outlet")
    cancelled_id = db.create_outlet("Cancelled outlet")
    conn = db.get_db_connection()
    try:
        conn.executemany(
            """
            INSERT INTO orders
                (rep_name, status, outlet_id, outlet_name, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                ("Rep", "Fulfilled", quiet_id, "Quiet outlet", "2026-10-01 10:00:00"),
                ("Rep", "Fulfilled", recent_id, "Recent outlet", "2026-12-01 10:00:00"),
                ("Rep", "Cancelled", cancelled_id, "Cancelled outlet", "2026-09-01 10:00:00"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    quiet = db.get_quiet_outlets("2026-12-15", min_days=30)
    assert quiet == [{
        "id": quiet_id,
        "name": "Quiet outlet",
        "last_order_date": "2026-10-01",
        "days_since_last_order": 75,
    }]
