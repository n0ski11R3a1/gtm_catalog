import pandas as pd
import pytest

import db
from app import app


@pytest.fixture
def pricing_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "pricing-test.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    product_pk = db.add_product({
        "product_id": "GTM - 9401",
        "product_name": "Pricing Test Product",
        "upc": 1,
        "unit": "Box",
        "retail": 120,
        "wholesale": 100,
        "base_price": 80,
        "actual_base": 70,
        "b2c": 130,
        "category": "Test",
        "status": "In Stock",
        "supplier": "Test Supplier",
    })
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "pricing.admin"
    return client, product_pk


def test_internal_product_prices_are_admin_only(pricing_client):
    client, product_pk = pricing_client

    public_product = db.get_all_products()[0]
    assert "Base Price" not in public_product
    assert "Actual Base" not in public_product
    assert "B2C" not in public_product
    assert "Risk %" not in public_product

    admin_product = db.get_product(product_pk, include_internal=True)
    assert admin_product["Base Price"] == 80
    assert admin_product["Actual Base"] == 70
    assert admin_product["B2C"] == 130
    assert admin_product["Sellable"] is True
    assert admin_product["Risk %"] == 0

    page = client.get("/admin/products")
    assert page.status_code == 200
    assert b"Actual Base" in page.data
    assert b"70 Ks" in page.data


def test_admin_sellable_toggle_hides_product_from_public_catalog(pricing_client):
    client, product_pk = pricing_client

    response = client.post(
        f"/admin/products/{product_pk}/sellable",
        data={"want": "0"},
    )
    assert response.status_code == 302
    assert db.get_product(product_pk, include_internal=True)["Sellable"] is False
    assert db.get_product(product_pk, include_internal=True)["Status"] == "In Stock"
    assert db.get_all_products(catalog_only=True) == []
    assert client.get("/api/prices").get_json() == []
    assert client.get("/product/GTM-9401").status_code == 404

    # The form expresses a desired state, so replaying a stale "disable"
    # submission must not re-enable the product.
    client.post(f"/admin/products/{product_pk}/sellable", data={"want": "0"})
    assert db.get_product(product_pk, include_internal=True)["Sellable"] is False

    client.post(f"/admin/products/{product_pk}/sellable", data={"want": "1"})
    assert db.get_product(product_pk, include_internal=True)["Sellable"] is True


def test_closing_supplier_hides_its_products_without_changing_sellable(pricing_client):
    client, product_pk = pricing_client

    response = client.post(
        "/admin/suppliers/toggle",
        data={"supplier": "Test Supplier", "want": "1"},
    )

    assert response.status_code == 302
    assert db.get_all_products(catalog_only=True) == []
    assert db.get_product(product_pk, include_internal=True)["Sellable"] is True
    assert db.get_product(product_pk, include_internal=True)["Status"] == "In Stock"
    assert client.get("/api/prices").get_json() == []
    assert client.get("/product/GTM-9401").status_code == 404

    client.post(
        "/admin/suppliers/toggle",
        data={"supplier": "Test Supplier", "want": "0"},
    )
    assert len(db.get_all_products(catalog_only=True)) == 1


def test_editing_internal_prices_logs_history_without_public_leak(pricing_client):
    client, product_pk = pricing_client

    response = client.post(
        f"/admin/products/{product_pk}/edit",
        data={
            "product_id": "GTM - 9401",
            "product_name": "Pricing Test Product",
            "upc": "1",
            "unit": "Box",
            "retail": "120",
            "wholesale": "100",
            "base_price": "82",
            "actual_base": "72",
            "b2c": "135",
            "risk_pct": "3.5",
            "category": "Test",
            "status": "In Stock",
            "supplier": "Test Supplier",
        },
    )
    assert response.status_code == 302

    saved = db.get_product(product_pk, include_internal=True)
    assert (saved["Base Price"], saved["Actual Base"], saved["B2C"]) == (82, 72, 135)
    assert saved["Risk %"] == 3.5
    history = db.get_price_history("GTM - 9401")
    assert history[0]["old_actual_base"] == 70
    assert history[0]["new_actual_base"] == 72

    public_product = client.get("/api/prices").get_json()[0]
    assert "Actual Base" not in public_product
    assert "Risk %" not in public_product
    public_history = client.get(
        "/api/price-history?product_id=GTM%20-%209401"
    ).get_json()[0]
    assert "old_actual_base" not in public_history
    assert "new_base_price" not in public_history


def test_invalid_actual_base_is_rejected(pricing_client):
    client, product_pk = pricing_client

    response = client.post(
        f"/admin/products/{product_pk}/edit",
        data={
            "product_id": "GTM - 9401",
            "product_name": "Pricing Test Product",
            "upc": "1",
            "unit": "Box",
            "retail": "120",
            "wholesale": "100",
            "base_price": "80",
            "actual_base": "not-a-number",
            "b2c": "130",
            "category": "Test",
            "status": "In Stock",
            "supplier": "Test Supplier",
        },
    )

    assert response.status_code == 200
    assert b"Actual Base must be a valid number." in response.data
    assert db.get_product(product_pk, include_internal=True)["Actual Base"] == 70


def test_catalog_import_updates_base_tiers_but_preserves_actual_base(pricing_client, tmp_path):
    _client, product_pk = pricing_client
    source = tmp_path / "updated-catalog.xlsx"
    frame = pd.DataFrame([{
        "Product ID": "GTM - 9401",
        "Product Name": "Pricing Test Product",
        "UPC": 1,
        "Unit": "Box",
        "Retail": 125,
        "Wholesale": 105,
        "Category": "Test",
        "Status": "In Stock",
        "Base Price": 83,
        "B2C": 140,
        "Supplier": "Test Supplier",
    }])
    with pd.ExcelWriter(source) as writer:
        frame.to_excel(writer, sheet_name="Product Catalog", index=False)

    db.import_excel_into_db(str(source), replace=False)

    saved = db.get_product(product_pk, include_internal=True)
    assert (saved["Base Price"], saved["Actual Base"], saved["B2C"]) == (83, 70, 140)
    history = db.get_price_history("GTM - 9401")
    assert history[0]["new_base_price"] == 83
    assert history[0]["new_b2c"] == 140
