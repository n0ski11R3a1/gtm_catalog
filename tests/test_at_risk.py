from datetime import date

from werkzeug.security import generate_password_hash

import db
from app import app


def _product(actual_base=100):
    return {
        "product_id": "GTM - 9701",
        "product_name": "Risk Review Product",
        "unit": "Box",
        "retail": 200,
        "wholesale": 160,
        "base_price": 100,
        "actual_base": actual_base,
        "b2c": 0,
        "risk_pct": 0,
        "category": "Test",
        "status": "In Stock",
    }


def _finance_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "at-risk.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "risk.finance"
    return client


def test_cost_increase_flags_discounted_open_order_and_reopens_after_rise(
    tmp_path, monkeypatch
):
    client = _finance_client(tmp_path, monkeypatch)
    product_pk = db.add_product(_product())
    order_id, _, _ = db.create_order(
        "Risk Test Rep",
        [{
            "product_pk": product_pk,
            "quantity": 2,
            "tier": "wholesale",
            "discount": 10,
        }],
        outlet_name="Risk Test Outlet",
        invoice_discount=20,
    )
    db.update_product(product_pk, {**_product(actual_base=150)})
    today = date.today().isoformat()

    report = db.get_at_risk_report(today)
    assert report["red_exposure"] == 10
    assert report["yellow_exposure"] == 0
    line = report["orders"][0]["lines"][0]
    assert line["net_unit"] == 145
    assert line["snapshot_actual_base"] == 100
    assert line["current_actual_base"] == 150

    page = client.get(f"/admin/at-risk?day={today}")
    assert page.status_code == 200
    assert b"Below cost" in page.data
    assert b"Risk Review Product" in page.data

    marked = client.post(
        "/admin/at-risk/mark",
        data={"order_id": order_id, "day": today},
        follow_redirects=True,
    )
    assert b"Handled order risks" in marked.data
    assert db.get_at_risk_report(today)["orders"] == []

    db.update_product(product_pk, {**_product(actual_base=155)})
    report = db.get_at_risk_report(today)
    assert report["red_exposure"] == 20
    assert report["orders"][0]["lines"][0]["current_actual_base"] == 155


def test_price_review_marker_hides_only_until_actual_base_changes(
    tmp_path, monkeypatch
):
    client = _finance_client(tmp_path, monkeypatch)
    product_pk = db.add_product(_product())
    db.update_product(product_pk, {**_product(actual_base=120)})

    report = db.get_at_risk_report(show_all=True)
    assert [row["product_pk"] for row in report["review"]] == [product_pk]

    response = client.post(
        "/admin/at-risk/review/mark",
        data={"product_pk": product_pk, "generation": 1, "all": "1"},
        follow_redirects=True,
    )
    assert b"Reviewed product prices" in response.data
    report = db.get_at_risk_report(show_all=True)
    assert report["review"] == []
    assert [row["product_pk"] for row in report["review_handled"]] == [product_pk]

    db.update_product(product_pk, {**_product(actual_base=125)})
    report = db.get_at_risk_report(show_all=True)
    assert [row["product_pk"] for row in report["review"]] == [product_pk]


def test_legacy_order_cost_is_backfilled_from_price_history(
    tmp_path, monkeypatch
):
    _finance_client(tmp_path, monkeypatch)
    product_pk = db.add_product(_product())
    order_id, _, _ = db.create_order(
        "Legacy Risk Rep",
        [{"product_pk": product_pk, "quantity": 1}],
        outlet_name="Legacy Risk Outlet",
    )
    conn = db.get_db_connection()
    try:
        conn.execute(
            "UPDATE orders SET created_at='2024-01-02 12:00:00' WHERE id=?",
            (order_id,),
        )
        conn.execute(
            "UPDATE order_items SET actual_base_snapshot=NULL WHERE order_id=?",
            (order_id,),
        )
        conn.commit()
    finally:
        conn.close()
    db.update_product(product_pk, {**_product(actual_base=150)})
    db.init_db()

    conn = db.get_db_connection()
    try:
        item = conn.execute(
            "SELECT actual_base_snapshot FROM order_items WHERE order_id=?",
            (order_id,),
        ).fetchone()
    finally:
        conn.close()
    assert item["actual_base_snapshot"] == 100
    report = db.get_at_risk_report(show_all=True)
    assert report["orders"][0]["lines"][0]["snapshot_actual_base"] == 100


def test_at_risk_review_requires_finance_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "at-risk-access.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    roles = {role["name"]: role for role in db.get_staff_roles()}
    user_id = db.create_staff_user(
        "risk.sales",
        "Risk Sales",
        generate_password_hash("sales-password-123"),
        roles["sales"]["id"],
        actor="owner",
    )
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["staff_user_id"] = user_id

    assert client.get("/admin/at-risk").status_code == 403
