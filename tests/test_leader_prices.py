import app as app_module
import db
import pytest


@pytest.fixture
def leader_prices_client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "leader-prices.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    db.add_product({
        "product_id": "LEADER-1",
        "product_name": "Margin Display Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "base_price": 50,
        "actual_base": 31,
        "b2c": 200,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "",
        "has_image": False,
    })
    client = app_module.app.test_client()
    with client.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    return client


def test_leader_price_view_only_exposes_base_price_and_margins(
    leader_prices_client,
):
    response = leader_prices_client.get("/admin/leader-prices")
    assert response.status_code == 200
    assert b"50 Ks" in response.data
    assert b"50.0%" in response.data
    assert b"Actual Base and B2C are not exposed" in response.data

    products, _categories = db.get_leader_price_products()
    assert len(products) == 1
    assert set(products[0]) == {
        "product_id",
        "product_name",
        "category",
        "unit",
        "upc",
        "base_price",
        "retail",
        "wholesale",
        "status",
    }


def test_owner_can_disable_leader_price_access(leader_prices_client):
    response = leader_prices_client.post(
        "/admin/leader-prices/toggle", data={}
    )
    assert response.status_code == 302
    assert db.get_leader_prices_enabled() is False
    assert leader_prices_client.get("/admin/leader-prices").status_code == 200

