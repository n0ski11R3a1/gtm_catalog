from io import BytesIO
import sqlite3

import pandas as pd
import pytest
from werkzeug.security import generate_password_hash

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
        existing_pk, 3, "receipt", reference="TEST", actor="test"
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
    assert "invalid rows: 2" in error


def test_init_db_preserves_and_migrates_replacement_database(tmp_path, monkeypatch):
    database_path = tmp_path / "replacement.db"
    conn = sqlite3.connect(database_path)
    conn.executescript(
        """
        CREATE TABLE products (
            id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, category TEXT,
            name TEXT NOT NULL, unit TEXT, upc REAL, supplier TEXT,
            base_price REAL, actual_base REAL, retail REAL, wholesale REAL,
            b2c REAL, image TEXT, active INTEGER, legacy_status TEXT,
            sellable INTEGER, chain_towns TEXT, chain_note TEXT, pool_id INTEGER,
            pack_factor REAL, risk_pct REAL
        );
        CREATE TABLE roles (id INTEGER PRIMARY KEY, name TEXT UNIQUE, is_system INTEGER);
        CREATE TABLE role_permissions (
            role_id INTEGER, perm_key TEXT, PRIMARY KEY (role_id, perm_key)
        );
        CREATE TABLE departments (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
        CREATE TABLE stock (product_id INTEGER PRIMARY KEY, qty REAL);
        CREATE TABLE price_history (
            id INTEGER PRIMARY KEY, product_id INTEGER, field TEXT,
            old_price REAL, new_price REAL, by_user INTEGER, created_at TEXT
        );
        CREATE TABLE users (
            id INTEGER PRIMARY KEY, username TEXT UNIQUE, pw_hash TEXT, name TEXT,
            role TEXT, active INTEGER, created_at TEXT, team TEXT,
            role_id INTEGER, role_id2 INTEGER, department_id INTEGER
        );
        CREATE TABLE orders (id INTEGER PRIMARY KEY, code TEXT);
        INSERT INTO products VALUES
            (7, 'GTM-9007', 'Tea', 'Test tea', 'Box', 12, 'Supplier A',
             80, 70, 120, 100, 130, NULL, 1, 'In Stock', 1,
             '', '', NULL, 1, 0);
        INSERT INTO roles VALUES (1, 'owner', 1);
        INSERT INTO departments VALUES (1, 'Operations');
        INSERT INTO stock VALUES (7, 4);
        INSERT INTO price_history VALUES (1, 7, 'retail', 100, 120, 1, '2026-01-01');
        INSERT INTO orders VALUES (23, 'KEEP-ORDER-23');
        """
    )
    conn.execute(
        "INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            1,
            "owner.test",
            generate_password_hash("test-password"),
            "Test Owner",
            "owner",
            1,
            "2026-01-01",
            "Operations",
            1,
            None,
            1,
        ),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(db, "DATABASE_FILE", str(database_path))

    db.init_db()

    product = db.get_product(7, include_internal=True)
    assert product["Product Name"] == "Test tea"
    assert product["Retail"] == 120
    assert product["Base Price"] == 80
    assert db.get_inventory_products()[0]["quantity"] == 4
    assert db.get_price_history("GTM-9007")
    assert db.get_staff_user_by_username("owner.test")["role_name"] == "owner"

    conn = sqlite3.connect(database_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM source_v1_products").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM source_v1_orders").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    finally:
        conn.close()
