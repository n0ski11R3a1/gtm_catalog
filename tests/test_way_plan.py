import hashlib
from datetime import date

import app as app_module
import db
import pytest


@pytest.fixture
def way_plan_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_FILE", str(tmp_path / "way-plan.db"))
    monkeypatch.setattr(db, "EXCEL_FILE", str(tmp_path / "missing-catalog.xlsx"))
    db.init_db()
    return app_module.app.test_client()


def _configure_week_one(rep_ids, area="ဝိုင်းမော်"):
    anchor = date(2026, 1, 5)
    teams = [f"T-{number}" for number in range(1, 6)]
    rotations = {(team, 1): "" for team in teams}
    for team in rep_ids:
        rotations[(team, 1)] = "Way-1"
    db.save_way_plan(
        {("Way-1", "1"): area},
        {("Way-1", "1"): "12.5"},
        rotations,
        teams,
        anchor.isoformat(),
    )
    return anchor


def _rep_id(code):
    conn = db.get_db_connection()
    try:
        return conn.execute(
            "SELECT id FROM sales_reps WHERE code = ?", (code,)
        ).fetchone()["id"]
    finally:
        conn.close()


def test_way_plan_shows_rep_daily_route_and_fuel(way_plan_db):
    db.add_rep("T-1", "Route Rep", team="T-1")
    rep_id = _rep_id("T-1")
    anchor = _configure_week_one(["T-1"])

    plan = db.get_way_plan_for_rep(rep_id, on_date=anchor)
    assert plan == {
        "team": "T-1",
        "week": 1,
        "way": "Way-1",
        "day": 1,
        "areas": "ဝိုင်းမော်",
        "fuel": 12.5,
        "sunday": False,
        "next": None,
    }


def test_sunday_way_card_previews_next_monday(way_plan_db):
    db.add_rep("T-1", "Sunday Preview Rep", team="T-1")
    rep_id = _rep_id("T-1")
    anchor = date(2026, 1, 5)
    teams = [f"T-{number}" for number in range(1, 6)]
    db.save_way_plan(
        {("Way-2", "1"): "မိုင်းနား၊ နောင်တာလော"},
        {("Way-2", "1"): "18"},
        {("T-1", 2): "Way-2"},
        teams,
        anchor.isoformat(),
    )

    plan = db.get_way_plan_for_rep(rep_id, on_date=date(2026, 1, 11))
    assert plan["sunday"] is True
    assert plan["way"] is None
    assert plan["next"] == {
        "week": 2,
        "way": "Way-2",
        "areas": "မိုင်းနား၊ နောင်တာလော",
        "fuel": 18.0,
    }


def test_way_plan_routes_only_unique_area_team_and_rep(way_plan_db):
    db.add_rep("T-1", "First Rep", team="T-1")
    anchor = _configure_week_one(["T-1"])
    route = db.route_way_order("ဝိုင်းမော်", anchor)
    assert route["team"] == "T-1"
    assert route["way"] == "Way-1"
    assert route["visit_date"] == anchor.isoformat()

    teams = [f"T-{number}" for number in range(1, 6)]
    db.save_way_plan(
        {("Way-1", "1"): "ဝိုင်းမော်"},
        {},
        {("T-1", 1): "Way-1", ("T-2", 1): "Way-1"},
        teams,
        anchor.isoformat(),
    )
    assert db.route_way_order("ဝိုင်းမော်", anchor) is None


def test_way_plan_does_not_guess_ambiguous_area_or_rep(way_plan_db):
    db.add_rep("T-1", "First Rep", team="T-1")
    anchor = _configure_week_one(["T-1"])
    teams = [f"T-{number}" for number in range(1, 6)]
    db.save_way_plan(
        {
            ("Way-1", "1"): "ဝိုင်းမော်",
            ("Way-2", "1"): "ဝိုင်းမော်",
        },
        {},
        {("T-1", 1): "Way-1", ("T-2", 1): "Way-2"},
        teams,
        anchor.isoformat(),
    )
    assert db.route_way_order("ဝိုင်းမော်", anchor) is None

    db.save_way_plan(
        {("Way-1", "1"): "ဝိုင်းမော်", ("Way-2", "1"): ""},
        {},
        {("T-1", 1): "Way-1"},
        teams,
        anchor.isoformat(),
    )
    assert db.route_way_order("ဝိုင်းမော်", anchor)["team"] == "T-1"
    db.add_rep("T-1B", "Second Rep", team="T-1")
    assert db.route_way_order("ဝိုင်းမော်", anchor) is None


def test_messenger_order_keeps_way_assignment_snapshot(
    way_plan_db, monkeypatch
):
    db.add_rep("T-1", "Messenger Route Rep", team="T-1")
    rep_id = _rep_id("T-1")
    anchor = _configure_week_one(["T-1"])
    monkeypatch.setattr(db, "_way_local_date", lambda: anchor)
    outlet_id = db.create_outlet(
        "Route Outlet", "ဝိုင်းမော်", shop_type="wholesale"
    )
    product_pk = db.add_product({
        "product_id": "WAY-1",
        "product_name": "Way Plan Product",
        "upc": 1,
        "unit": "Box",
        "retail": 100,
        "wholesale": 80,
        "category": "Test",
        "status": "In Stock",
        "description": "",
        "supplier": "",
        "has_image": False,
    })

    order_id, _retail, _wholesale = db.create_order(
        "Messenger: Route Outlet",
        [{"product_pk": product_pk, "quantity": 1}],
        source="messenger",
        messenger_outlet_id=outlet_id,
        idempotency_key="way-plan-order",
    )
    conn = db.get_db_connection()
    try:
        order = conn.execute(
            "SELECT rep_name, sales_team, route_way, visit_date FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
    finally:
        conn.close()
    assert order["rep_name"] == "T-1 (Messenger Route Rep)"
    assert order["sales_team"] == "T-1"
    assert order["route_way"] == "Way-1"
    assert order["visit_date"] == anchor.isoformat()

    history = db.get_way_assignment_history(anchor.isoformat(), anchor.isoformat())
    assert any(row["rep_names"] == ["T-1 (Messenger Route Rep)"] for row in history)
    assert db.get_rep(rep_id)["team"] == "T-1"


def test_mobile_way_plan_requires_auth_and_returns_own_route(
    way_plan_db, monkeypatch
):
    monkeypatch.setattr(db, "_way_local_date", lambda: date(2026, 1, 5))
    db.add_rep("T-1", "Mobile Route Rep", team="T-1")
    rep_id = _rep_id("T-1")
    anchor = _configure_week_one(["T-1"])
    token = "way-plan-token"
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db.set_mobile_token_hash(rep_id, token_hash)

    assert way_plan_db.get("/api/mobile/way-plan").status_code == 401
    response = way_plan_db.get(
        "/api/mobile/way-plan",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert response.json["way_plan"]["way"] == "Way-1"
    assert response.json["way_plan"]["areas"] == "ဝိုင်းမော်"


def test_way_plan_admin_pages_render(way_plan_db):
    with way_plan_db.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"

    plan_response = way_plan_db.get("/admin/ways")
    history_response = way_plan_db.get("/admin/way-history")
    assert plan_response.status_code == 200
    assert b"Four-week team rotation" in plan_response.data
    assert history_response.status_code == 200
    assert b"Way Assignment History" in history_response.data


def test_way_plan_admin_saves_routes_and_rotation(way_plan_db):
    with way_plan_db.session_transaction() as session:
        session["admin"] = True
        session["admin_username"] = "owner"
    response = way_plan_db.post(
        "/admin/ways",
        data={
            "teams": "T-1, T-2",
            "cycle_anchor": "2026-01-05",
            "area:Way-1:1": "ဝိုင်းမော်",
            "fuel:Way-1:1": "10",
            "rotation:T-1:1": "Way-1",
            "rotation:T-2:1": "",
        },
    )
    assert response.status_code == 302
    plan = db.get_way_plan_admin()
    assert plan["rotations"][("T-1", 1)] == "Way-1"
    assert plan["ways"][0]["fuel"] == 10
    assert any(
        row["areas"] == "ဝိုင်းမော်" and row["way"] == "Way-1"
        for row in plan["ways"]
    )
