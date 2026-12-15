from io import BytesIO

import pandas as pd
import pytest

import app as app_module
import db
from app import app, validate_excel


@pytest.fixture
def stock_upload_client(tmp_path, monkeypatch):
    database_path = tmp_path / "stock-upload-test.db"
    excel_path = tmp_path / "uploaded-catalog.xlsx"
    monkeypatch.setattr(db, "DATABASE_FILE", str(database_path))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    monkeypatch.setattr(app_module, "EXCEL_FILE", str(excel_path))
    db.init_db()

    client = app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "stock.upload.test"
    return client


def _stock_workbook(rows):
    buffer = BytesIO()
    pd.DataFrame(rows).to_excel(buffer, index=False, sheet_name="Stock")
    buffer.seek(0)
    return buffer


def test_stock_export_upload_maps_burmese_headers_and_reconciles_inventory(
    stock_upload_client,
):
    existing_pk = db.add_product({
        "product_id": "GTM-9001",
        "product_name": "Old name",
        "upc": 24,
        "unit": "Old unit",
        "retail": 1000,
        "wholesale": 800,
        "base_price": 700,
        "b2c": 1200,
        "category": "Old category",
        "status": "In Stock",
        "supplier": "Old supplier",
    })
    db.record_stock_movement(
        existing_pk, 3, "opening_balance", reference="TEST", actor="test"
    )
    workbook = _stock_workbook({
        "index": [1, 2],
        "SKU": ["GTM-9001", "GTM-9002"],
        "ပစ္စည်း": ["လက်ဖက်ရည်", "မုန့်"],
        "အမျိုးအစား": ["Drinks", "Snacks"],
        "ယူနစ်": ["Box", "Pack"],
        "Supplier": ["Supplier A", "Supplier B"],
        "Stock": [7, 0],
        "လက်လီ (Retail)": [1500, 900],
        "လက်ကား (Wholesale)": [1200, 700],
    })

    response = stock_upload_client.post(
        "/upload",
        data={"excel": (workbook, "GTM_stock_prices_test.xlsx")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    assert b"Catalog uploaded successfully (2 products)" in response.data

    existing = db.get_product(existing_pk, include_internal=True)
    assert existing["Product Name"] == "လက်ဖက်ရည်"
    assert existing["Retail"] == 1500
    assert existing["Wholesale"] == 1200
    assert existing["UPC"] == 24
    assert existing["Base Price"] == 700
    assert existing["B2C"] == 1200
    assert existing["Status"] == "In Stock"
    inventory = {row["product_id"]: row for row in db.get_inventory_products()}
    assert inventory["GTM-9001"]["quantity"] == 7
    assert db.get_stock_movements(existing_pk)[0]["movement_type"] == "catalog_import_adjustment"

    conn = db.get_db_connection()
    try:
        new_product = conn.execute(
            "SELECT product_name, status, upc, base_price, b2c FROM products WHERE product_id = ?",
            ("GTM-9002",),
        ).fetchone()
    finally:
        conn.close()
    assert new_product["product_name"] == "မုန့်"
    assert new_product["status"] == "Out Of Stock"
    assert new_product["upc"] == 0
    assert new_product["base_price"] == 0
    assert new_product["b2c"] == 0


def test_stock_sheet_rejects_non_numeric_stock_values(tmp_path):
    workbook = _stock_workbook({
        "SKU": ["GTM-9001"],
        "ပစ္စည်း": ["လက်ဖက်ရည်"],
        "အမျိုးအစား": ["Drinks"],
        "ယူနစ်": ["Box"],
        "Supplier": ["Supplier A"],
        "Stock": ["unknown"],
        "လက်လီ (Retail)": [1500],
        "လက်ကား (Wholesale)": [1200],
    })
    path = tmp_path / "invalid-stock.xlsx"
    path.write_bytes(workbook.getvalue())

    valid, error = validate_excel(str(path))

    assert valid is False
    assert "Stock" in error
    assert "row 2" in error
