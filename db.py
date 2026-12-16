"""
Database layer for the GTM Product & Price Catalog.

Products now live in a small SQLite database (DATABASE_FILE) instead of
being re-read from Excel on every request. The Excel upload in the admin
panel still works exactly as before, from the user's point of view -
it's just treated as a "bulk import" that refreshes the database, rather
than being the live data source itself.

Every function here returns/accepts dicts using the SAME key names the
templates and /api/prices already expect ("Product ID", "Product Name",
"UPC", "Unit", "Retail", "Wholesale", "Category", "Status"), so nothing
downstream (index.html, admin.html, Excel's "Get Data from Web") needs
to change.
"""

import os
import re
import sqlite3
import hashlib
import json
import math
import secrets
import time
import uuid
from datetime import date, datetime, timedelta, timezone
import math

import pandas as pd

from config import DATABASE_FILE, EXCEL_FILE


class ShopSessionLimitError(ValueError):
    """Raised when a shop account already has its allowed active device."""


THEME_PRESETS = {
    "evergreen": {
        "label": "Evergreen",
        "description": "The catalog's current green accent.",
        "accent": "#176b52",
        "accent_dark": "#145640",
        "accent_light": "#39825e",
        "accent_soft": "#eaf2ed",
        "accent_border": "#c6d9cb",
        "accent_rgb": "23, 107, 82",
    },
    "ocean": {
        "label": "Ocean blue",
        "description": "A calm blue accent.",
        "accent": "#2563eb",
        "accent_dark": "#1d4ed8",
        "accent_light": "#3b82f6",
        "accent_soft": "#eff6ff",
        "accent_border": "#bfdbfe",
        "accent_rgb": "37, 99, 235",
    },
    "violet": {
        "label": "Violet",
        "description": "A vivid purple accent.",
        "accent": "#7c3aed",
        "accent_dark": "#6d28d9",
        "accent_light": "#8b5cf6",
        "accent_soft": "#f5f3ff",
        "accent_border": "#ddd6fe",
        "accent_rgb": "124, 58, 237",
    },
    "amber": {
        "label": "Amber",
        "description": "A warm amber accent.",
        "accent": "#b45309",
        "accent_dark": "#92400e",
        "accent_light": "#d97706",
        "accent_soft": "#fffbeb",
        "accent_border": "#fde68a",
        "accent_rgb": "180, 83, 9",
    },
    "rose": {
        "label": "Rose",
        "description": "A bright rose accent.",
        "accent": "#be123c",
        "accent_dark": "#9f1239",
        "accent_light": "#e11d48",
        "accent_soft": "#fff1f2",
        "accent_border": "#fecdd3",
        "accent_rgb": "190, 18, 60",
    },
}
DEFAULT_THEME = "evergreen"
BUSINESS_PROFILE_DEFAULTS = {
    "name": "GTM Catalog",
    "address": "",
    "phones": "",
    "pay_unpaid": "Payment is due upon delivery.",
    "thanks": "Thank you for your business.",
}

WAY_SEED_AREAS = {
    "Way-1": {
        1: "ဝိုင်းမော်",
        2: "မြို့သစ်၊ ဈေး- ၁/၂၊ ရေစင်ကွင်း၊ ရှမ်းစု၊ ကချင်စု",
        3: "ဂျန်မိုင်ကောင်း၊ ရှမ်းရွာ၊ ကွက်သစ်",
        4: "ဝိုင်းမော်",
        5: "အေးမြသာယာ၊ ရှမ်းရွာ၊ ဂျန်မိုင်ကောင်း",
        6: "ကြက်ပေါင်ခြံ၊ ပမ္မတီး (ကမ်းနား)",
    },
    "Way-2": {
        1: "မိုင်းနား၊ နောင်တာလော",
        2: "အေးစေတီ၊ ရွှေညောင်ပင်၊ ကျွန်းပင်သာ၊ လယ်ကုန်း (ရှေ့)",
        3: "ပမ္မတီး၊ ရွှေအိုက်၊ ဘုမ္မော",
        4: "မိုင်းနား၊ နောင်တာလော",
        5: "အင်ဂျန်ဒုံ၊ ကြာရာပတ္တီး၊ နန်းကွေ့",
        6: "ပမ္မတီး၊ ရွှေအိုက်၊ ဘုမ္မော၊ မော်ဖောင်း",
    },
    "Way-3": {
        1: "ခတ်ချို",
        2: "အောင်နန်း၊ ခေမာသီရိ၊ ယုဇန၊ မြေမြင့်",
        3: "၈ မိုင်၊ ၁၀ မိုင်၊ နောင်နန်း",
        4: "ခတ်ချို",
        5: "စံပြ၊ ဧဒင်၊ ဒူကထောင်",
        6: "မြို့သစ်ကြီး၊ မြို့သစ်၊ ကွက်သစ်၊ နန်းကွေ့",
    },
    "Way-4": {
        1: "စီတာပူ",
        2: "ရမ်ပူ၊ လယ်ကုန်း (နောက်)",
        3: "တပ်ကုန်း၊ ရာဒါ A/B",
        4: "တပ်ကုန်းလမ်းမ၊ ရွှေလမ်းမ၊ ကားကွင်း",
        5: "ရန်ကြီးအောင်၊ ဧရာ၊ သီတာ",
        6: "ခေမာသီရိ၊ ယုဇန၊ မြေမြင့်",
    },
}
WAY_SEED_TEAMS = ("T-1", "T-2", "T-3", "T-4", "T-5")


# ------------------------
# Connection / schema
# ------------------------

def get_db_connection():
    conn = sqlite3.connect(DATABASE_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_column(conn, table, column, definition):
    columns = {
        row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _table_exists(conn, table):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone() is not None


def _way_local_date():
    return (datetime.now(timezone.utc) + timedelta(hours=6, minutes=30)).date()


def _way_seed(conn):
    deleted = {
        row["way"] for row in conn.execute(
            "SELECT way FROM way_seed_deleted"
        ).fetchall()
    }
    for way, days in WAY_SEED_AREAS.items():
        if way in deleted:
            continue
        conn.executemany(
            "INSERT OR IGNORE INTO way_areas(way, day, areas) VALUES (?, ?, ?)",
            [(way, day, areas) for day, areas in days.items()],
        )
    if conn.execute(
        "SELECT 1 FROM way_settings WHERE k = 'teams'"
    ).fetchone() is None:
        conn.execute(
            "INSERT INTO way_settings(k, v) VALUES ('teams', ?)",
            (json.dumps(list(WAY_SEED_TEAMS)),),
        )
    if conn.execute(
        "SELECT 1 FROM way_settings WHERE k = 'cycle_anchor'"
    ).fetchone() is None:
        today = _way_local_date()
        monday = today - timedelta(days=today.weekday())
        conn.execute(
            "INSERT INTO way_settings(k, v) VALUES ('cycle_anchor', ?)",
            (monday.isoformat(),),
        )


def _way_teams(conn):
    row = conn.execute(
        "SELECT v FROM way_settings WHERE k = 'teams'"
    ).fetchone()
    try:
        teams = json.loads(row["v"]) if row else []
    except (TypeError, ValueError):
        teams = []
    return sorted({
        str(team).strip() for team in teams
        if str(team).strip()
    })


def _way_anchor(conn):
    row = conn.execute(
        "SELECT v FROM way_settings WHERE k = 'cycle_anchor'"
    ).fetchone()
    try:
        anchor = date.fromisoformat(row["v"][:10]) if row else None
    except (TypeError, ValueError):
        anchor = None
    if anchor is None:
        today = _way_local_date()
        anchor = today - timedelta(days=today.weekday())
    return anchor - timedelta(days=anchor.weekday())


def _way_week(conn, on_date):
    return ((on_date - _way_anchor(conn)).days // 7) % 4 + 1


def _way_for_team(conn, team, on_date):
    week = _way_week(conn, on_date)
    row = conn.execute(
        "SELECT way FROM way_rotation WHERE team = ? AND week = ?",
        (team, week),
    ).fetchone()
    return row["way"] if row else None


def _way_route_area_days(conn, area):
    area = str(area or "").strip()
    if not area:
        return {}
    matches = {}
    for row in conn.execute(
        "SELECT way, day, areas FROM way_areas"
    ).fetchall():
        tokens = [
            token.strip()
            for token in re.split("[၊,]", row["areas"] or "")
            if token.strip()
        ]
        if area in tokens and 1 <= row["day"] <= 6:
            matches.setdefault(row["day"] - 1, set()).add(row["way"])
    return matches


def _route_way_order(conn, area, order_date):
    area_days = _way_route_area_days(conn, area)
    if not area_days:
        return None
    for offset in range(7):
        visit_date = order_date + timedelta(days=offset)
        ways = area_days.get(visit_date.weekday(), set())
        if not ways:
            continue
        if len(ways) != 1:
            return None
        way = next(iter(ways))
        week = _way_week(conn, visit_date)
        teams = {
            row["team"].strip()
            for row in conn.execute(
                "SELECT team FROM way_rotation WHERE week = ? AND way = ?",
                (week, way),
            ).fetchall()
            if row["team"].strip()
        }
        if len(teams) != 1:
            return None
        team = next(iter(teams))
        reps = conn.execute(
            "SELECT id, code, name FROM sales_reps "
            "WHERE active = 1 AND team = ? ORDER BY id",
            (team,),
        ).fetchall()
        if len(reps) != 1:
            return None
        return {
            "visit_date": visit_date.isoformat(),
            "way": way,
            "team": team,
            "rep_id": reps[0]["id"],
            "rep_name": rep_label(dict(reps[0])),
        }
    return None


def _capture_way_day(conn, on_date):
    week = _way_week(conn, on_date)
    for team in _way_teams(conn):
        way = _way_for_team(conn, team, on_date)
        if not way:
            conn.execute(
                "DELETE FROM way_assignment_snapshot WHERE snap_date = ? AND team = ?",
                (on_date.isoformat(), team),
            )
            continue
        reps = conn.execute(
            "SELECT id, code, name FROM sales_reps "
            "WHERE active = 1 AND team = ? ORDER BY id",
            (team,),
        ).fetchall()
        conn.execute(
            """
            INSERT INTO way_assignment_snapshot
                (snap_date, team, week, way, rep_ids, rep_names)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(snap_date, team) DO UPDATE SET
                week = excluded.week,
                way = excluded.way,
                rep_ids = excluded.rep_ids,
                rep_names = excluded.rep_names
            """,
            (
                on_date.isoformat(),
                team,
                week,
                way,
                json.dumps([row["id"] for row in reps]),
                json.dumps(
                    [rep_label(dict(row)) for row in reps],
                    ensure_ascii=False,
                ),
            ),
        )


def _prepare_imported_database(conn):
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(products)").fetchall()
    }
    if "sku" not in columns or "product_id" in columns:
        return False

    backup_dir = os.path.join(os.path.dirname(DATABASE_FILE), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    backup_path = os.path.join(
        backup_dir,
        f"pre_catalog_schema_migration_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.db",
    )
    backup = sqlite3.connect(backup_path)
    try:
        conn.backup(backup)
    finally:
        backup.close()

    source_tables = (
        "orders",
        "order_items",
        "order_payments",
        "delivery_attempts",
        "delivery_handovers",
        "stock_counts",
        "stock_count_lines",
        "supplier_returns",
        "chat_groups",
        "chat_messages",
        "push_subscriptions",
        "products",
        "price_history",
    )
    for table in source_tables:
        if not _table_exists(conn, table):
            continue
        archived_name = f"source_v1_{table}"
        if _table_exists(conn, archived_name):
            raise RuntimeError(
                f"Cannot migrate database: both {table} and {archived_name} exist."
            )
        conn.execute(f'ALTER TABLE "{table}" RENAME TO "{archived_name}"')

    if _table_exists(conn, "roles"):
        for column, definition in (
            ("label", "TEXT NOT NULL DEFAULT ''"),
            ("created_at", "TEXT"),
        ):
            _ensure_column(conn, "roles", column, definition)
        conn.execute(
            "UPDATE roles SET label = REPLACE(name, '_', ' ') WHERE TRIM(label) = ''"
        )
    if _table_exists(conn, "departments"):
        for column, definition in (
            ("created_by", "TEXT NOT NULL DEFAULT ''"),
            ("created_at", "TEXT"),
        ):
            _ensure_column(conn, "departments", column, definition)
    if _table_exists(conn, "outlets"):
        _ensure_column(conn, "outlets", "updated_at", "TEXT")
        conn.execute(
            "UPDATE outlets SET updated_at = COALESCE(created_at, CURRENT_TIMESTAMP) "
            "WHERE updated_at IS NULL"
        )
    return True


def _migrate_imported_database_data(conn):
    source_products = conn.execute(
        "SELECT * FROM source_v1_products ORDER BY id"
    ).fetchall()
    source_stock = {}
    if _table_exists(conn, "stock"):
        source_stock = {
            row["product_id"]: float(row["qty"] or 0)
            for row in conn.execute("SELECT product_id, qty FROM stock").fetchall()
        }

    products_by_id = {row["id"]: row for row in source_products}
    quantities_by_base = {}
    displayed_stock = {}
    negative_stock = []
    for row in source_products:
        raw_quantity = source_stock.get(row["id"], 0.0)
        if not math.isfinite(raw_quantity):
            raise ValueError(
                f"Cannot migrate non-finite stock quantity for SKU {row['sku']}."
            )
        if raw_quantity < 0:
            negative_stock.append((row["sku"], row["name"], raw_quantity))
            raw_quantity = 0.0
        pool_id = row["pool_id"]
        is_pack = pool_id is not None and pool_id != row["id"]
        base_id = pool_id if is_pack else row["id"]
        base = products_by_id.get(base_id)
        if base is None:
            raise ValueError(
                f"Cannot migrate SKU {row['sku']}: its stock pool product is missing."
            )
        factor = float(row["pack_factor"] or 1) if is_pack else 1.0
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError(f"Cannot migrate invalid pack factor for SKU {row['sku']}.")
        quantities_by_base[base_id] = (
            quantities_by_base.get(base_id, 0.0) + raw_quantity * factor
        )
        displayed_stock[row["id"]] = (
            max(0.0, source_stock.get(base_id, 0.0)) / factor
            if is_pack
            else raw_quantity
        )

    for row in source_products:
        stock_quantity = displayed_stock[row["id"]]
        source_status = str(row["legacy_status"] or "").strip().casefold()
        try:
            upc_value = 0 if row["upc"] is None else float(row["upc"])
        except (TypeError, ValueError):
            raise ValueError(f"Cannot migrate invalid UPC for SKU {row['sku']}.") from None
        if (
            not math.isfinite(upc_value)
            or upc_value < 0
            or not upc_value.is_integer()
        ):
            raise ValueError(f"Cannot migrate invalid UPC for SKU {row['sku']}.")
        status = (
            "In Stock"
            if source_status == "in stock"
            else "Out Of Stock"
            if source_status == "out of stock"
            else "In Stock"
            if stock_quantity > 0
            else "Out Of Stock"
        )
        conn.execute(
            """
            INSERT INTO products
                (id, product_id, product_name, upc, unit, retail, wholesale,
                 category, status, generation, base_price, actual_base, b2c,
                 sellable, pool_id, pack_factor, risk_pct, description, supplier)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                row["id"],
                row["sku"],
                row["name"],
                int(upc_value),
                row["unit"] or "-",
                float(row["retail"] or 0),
                float(row["wholesale"] or 0),
                row["category"] or "General",
                status,
                float(row["base_price"] or 0),
                row["actual_base"],
                float(row["b2c"] or 0),
                int(bool(row["active"]) and bool(row["sellable"])),
                row["pool_id"],
                float(row["pack_factor"] or 1),
                float(row["risk_pct"] or 0),
                row["supplier"] or "",
            ),
        )

    for product_id, product_name, quantity in negative_stock:
        conn.execute(
            """
            INSERT INTO activity_log
                (event_type, product_id, generation, product_name, details, source)
            VALUES (?, ?, 1, ?, ?, 'database_migration')
            """,
            (
                "stock_migration_warning",
                product_id,
                product_name,
                f"Source stock was {quantity:g}. The current ledger cannot represent "
                "negative on-hand inventory, so the active balance starts at 0. "
                "The source value is preserved in the retained stock records.",
            ),
        )

    for product_pk, quantity in quantities_by_base.items():
        if quantity <= 0:
            continue
        product = products_by_id[product_pk]
        conn.execute(
            """
            INSERT INTO stock_balances (product_pk, location_id, quantity)
            VALUES (?, 1, ?)
            """,
            (product_pk, quantity),
        )
        conn.execute(
            """
            INSERT INTO stock_movements
                (product_pk, product_id, product_name, unit, generation,
                 location_id, delta, balance_after, movement_type, reference,
                 note, created_by)
            VALUES (?, ?, ?, ?, 1, 1, ?, ?, 'database_migration_opening',
                    'Source database stock', 'Opening balance imported during schema migration.',
                    'database migration')
            """,
            (
                product_pk,
                product["sku"],
                product["name"],
                product["unit"] or "",
                quantity,
                quantity,
            ),
        )

    history_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(source_v1_price_history)").fetchall()
    } if _table_exists(conn, "source_v1_price_history") else set()
    if history_columns:
        price_fields = {
            "retail": ("old_retail", "new_retail"),
            "wholesale": ("old_wholesale", "new_wholesale"),
            "base_price": ("old_base_price", "new_base_price"),
            "actual_base": ("old_actual_base", "new_actual_base"),
            "b2c": ("old_b2c", "new_b2c"),
        }
        source_rows = conn.execute(
            "SELECT * FROM source_v1_price_history ORDER BY id"
        ).fetchall()
        for history in source_rows:
            field = str(history["field"] or "").strip().casefold()
            target_columns = price_fields.get(field)
            product = products_by_id.get(history["product_id"])
            if target_columns is None or product is None:
                continue
            values = {
                column: None
                for pair in price_fields.values()
                for column in pair
            }
            values[target_columns[0]] = history["old_price"]
            values[target_columns[1]] = history["new_price"]
            conn.execute(
                """
                INSERT INTO price_history
                    (product_id, generation, product_name, old_retail, new_retail,
                     old_wholesale, new_wholesale, old_base_price, new_base_price,
                     old_actual_base, new_actual_base, old_b2c, new_b2c,
                     changed_at, source)
                VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'database_migration')
                """,
                (
                    product["sku"],
                    product["name"],
                    values["old_retail"],
                    values["new_retail"],
                    values["old_wholesale"],
                    values["new_wholesale"],
                    values["old_base_price"],
                    values["new_base_price"],
                    values["old_actual_base"],
                    values["new_actual_base"],
                    values["old_b2c"],
                    values["new_b2c"],
                    history["created_at"],
                ),
            )

    if _table_exists(conn, "users"):
        users = conn.execute(
            """
            SELECT u.id, u.username, u.pw_hash, u.name, u.active,
                   u.created_at, u.team, u.department_id,
                   COALESCE(u.role_id, u.role_id2, r.id) AS mapped_role_id,
                   LOWER(u.role) AS role_name
            FROM users u
            LEFT JOIN roles r ON LOWER(r.name) = LOWER(u.role)
            """
        ).fetchall()
        for user in users:
            role_id = user["mapped_role_id"]
            if not role_id or not user["pw_hash"]:
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO staff_users
                    (id, username, display_name, password_hash, role_id, active,
                     created_by, created_at, team, department_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user["id"],
                    user["username"],
                    user["name"] or user["username"],
                    user["pw_hash"],
                    role_id,
                    int(bool(user["active"])),
                    "database migration",
                    user["created_at"],
                    user["team"] or "",
                    user["department_id"],
                ),
            )
            if user["role_name"] == "sales" and user["active"]:
                conn.execute(
                    """
                    INSERT INTO sales_reps (id, code, name, active)
                    VALUES (?, ?, ?, 1)
                    """,
                    (user["id"], user["username"], user["name"] or user["username"]),
                )


def init_db():
    """Create the products table if it doesn't exist yet, and, on a totally
    fresh database, auto-import the existing uploads/sale_price_catalog.xlsx
    if one is already sitting there (one-time migration, no manual steps)."""

    conn = get_db_connection()
    imported_database = _prepare_imported_database(conn)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id TEXT DEFAULT '',
            product_name TEXT DEFAULT '',
            upc INTEGER DEFAULT 0,
            unit TEXT DEFAULT '-',
            retail REAL DEFAULT 0,
            wholesale REAL DEFAULT 0,
            category TEXT DEFAULT 'General',
            status TEXT DEFAULT 'In Stock',
            generation INTEGER DEFAULT 1
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL,
            is_system INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    _ensure_column(conn, "roles", "label", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "roles", "created_at", "TEXT")
    conn.execute(
        "UPDATE roles SET label = REPLACE(name, '_', ' ') WHERE TRIM(label) = ''"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS business_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_price_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_pk INTEGER NOT NULL,
            market TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL CHECK (kind IN ('buy', 'sell')),
            price REAL NOT NULL CHECK (price > 0),
            observed_on TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (product_pk) REFERENCES products(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS role_permissions (
            role_id INTEGER NOT NULL,
            perm_key TEXT NOT NULL,
            PRIMARY KEY (role_id, perm_key),
            FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staff_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL COLLATE NOCASE UNIQUE,
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role_id INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (role_id) REFERENCES roles(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staff_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT NOT NULL UNIQUE,
            staff_user_id INTEGER,
            username TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            device_name TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at REAL NOT NULL,
            revoked_at TEXT
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_staff_sessions_active
        ON staff_sessions(revoked_at, expires_at, last_seen_at DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS departments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    _ensure_column(conn, "departments", "created_by", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "departments", "created_at", "TEXT")
    staff_user_columns = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(staff_users)"
        ).fetchall()
    }
    if "team" not in staff_user_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN team TEXT NOT NULL DEFAULT ''")
    if "department_id" not in staff_user_columns:
        conn.execute("ALTER TABLE staff_users ADD COLUMN department_id INTEGER")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staff_role_seed_state (
            role_name TEXT PRIMARY KEY,
            seeded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    staff_permissions = (
        "admin.access",
        "dashboard.view",
        "catalog.view",
        "products.manage",
        "orders.manage",
        "deliveries.manage",
        "returns.manage",
        "outlets.manage",
        "sales_report.view",
        "finance.manage",
        "communications.manage",
        "attendance.view",
        "backup.manage",
        "inventory.manage",
        "stock_counts.manage",
        "purchases.manage",
        "settlements.manage",
        "catalog_import.manage",
        "user_management.manage",
        "role_management.manage",
        "team.manage",
        "leader_prices.view",
        "leader_prices.toggle",
        "areas.manage",
        "business.manage",
    )
    role_bundles = {
        "owner": staff_permissions,
        "warehouse": (
            "dashboard.view", "catalog.view", "inventory.manage",
            "stock_counts.manage", "purchases.manage",
        ),
        "sales": (
            "dashboard.view", "catalog.view", "orders.manage",
            "outlets.manage", "team.manage",
        ),
        "finance": (
            "dashboard.view", "catalog.view", "sales_report.view",
            "finance.manage", "returns.manage", "inventory.manage",
            "purchases.manage", "settlements.manage",
        ),
    }
    role_labels = {
        "owner": "Owner",
        "warehouse": "Warehouse",
        "sales": "Sales",
        "finance": "Finance",
    }
    for role_name, permissions in role_bundles.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO roles (name, label, is_system)
            VALUES (?, ?, 1)
            """,
            (role_name, role_labels[role_name]),
        )
        role = conn.execute(
            "SELECT id FROM roles WHERE name = ?", (role_name,)
        ).fetchone()
        seed_state = conn.execute(
            "SELECT 1 FROM staff_role_seed_state WHERE role_name = ?",
            (role_name,),
        ).fetchone()
        if not seed_state:
            has_permissions = conn.execute(
                "SELECT 1 FROM role_permissions WHERE role_id = ? LIMIT 1",
                (role["id"],),
            ).fetchone()
            if not has_permissions:
                conn.executemany(
                    "INSERT OR IGNORE INTO role_permissions (role_id, perm_key) VALUES (?, ?)",
                    [(role["id"], key) for key in permissions],
                )
            conn.execute(
                "INSERT INTO staff_role_seed_state (role_name) VALUES (?)",
                (role_name,),
            )

    owner_role = conn.execute(
        "SELECT id FROM roles WHERE name = 'owner'"
    ).fetchone()
    conn.executemany(
        "INSERT OR IGNORE INTO role_permissions(role_id, perm_key) VALUES (?, ?)",
        [
            (owner_role["id"], key)
            for key in (
                "leader_prices.view",
                "leader_prices.toggle",
                "areas.manage",
                "business.manage",
            )
        ],
    )

    if imported_database:
        migrated_role_bundles = {
            **role_bundles,
            "delivery": ("dashboard.view", "catalog.view", "deliveries.manage"),
            "shop": ("catalog.view",),
            "it": ("dashboard.view", "catalog.view"),
        }
        for role_name, permissions in migrated_role_bundles.items():
            role = conn.execute(
                "SELECT id FROM roles WHERE LOWER(name) = ?",
                (role_name,),
            ).fetchone()
            if role:
                conn.executemany(
                    "INSERT OR IGNORE INTO role_permissions (role_id, perm_key) VALUES (?, ?)",
                    [(role["id"], key) for key in permissions],
                )

    # Append-only log of every retail/wholesale change. product_id here is
    # the business key ("GTM - 0001"), NOT the products.id autoincrement pk -
    # that way history survives even if a product is deleted and re-added
    # under the same catalog ID.
    # generation distinguishes different products that reused the same Product ID.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id TEXT NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            product_name TEXT DEFAULT '',
            old_retail REAL,
            new_retail REAL,
            old_wholesale REAL,
            new_wholesale REAL,
            changed_at TEXT DEFAULT CURRENT_TIMESTAMP,
            source TEXT DEFAULT 'manual'
        )
    """)

    # Activity feed for the notification bell: new products added + price
    # changes, in one unified stream so the UI only has to query one
    # table. product_id + generation is the composite key.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            product_id TEXT NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            product_name TEXT DEFAULT '',
            details TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # MIGRATION: generation column for products - distinguishes different
    # products that reused the same Product ID. Default 1 for existing rows.
    product_columns = [row["name"] for row in conn.execute("PRAGMA table_info(products)").fetchall()]
    if "generation" not in product_columns:
        conn.execute("ALTER TABLE products ADD COLUMN generation INTEGER DEFAULT 1")
    for column, definition in (
        ("base_price", "REAL NOT NULL DEFAULT 0"),
        ("actual_base", "REAL"),
        ("b2c", "REAL NOT NULL DEFAULT 0"),
        ("sellable", "INTEGER NOT NULL DEFAULT 1"),
        ("pool_id", "INTEGER"),
        ("pack_factor", "REAL NOT NULL DEFAULT 1"),
        ("risk_pct", "REAL NOT NULL DEFAULT 0"),
    ):
        if column not in product_columns:
            conn.execute(f"ALTER TABLE products ADD COLUMN {column} {definition}")
            product_columns.append(column)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS supplier_state (
            supplier TEXT PRIMARY KEY,
            closed INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # MIGRATION: generation column for price_history - matches products.generation
    ph_columns = [row["name"] for row in conn.execute("PRAGMA table_info(price_history)").fetchall()]
    if "generation" not in ph_columns:
        conn.execute("ALTER TABLE price_history ADD COLUMN generation INTEGER DEFAULT 1")
    for column in (
        "old_base_price", "new_base_price",
        "old_actual_base", "new_actual_base",
        "old_b2c", "new_b2c",
    ):
        if column not in ph_columns:
            conn.execute(f"ALTER TABLE price_history ADD COLUMN {column} REAL")
            ph_columns.append(column)

    # MIGRATION: generation column for activity_log - matches products.generation
    al_columns = [row["name"] for row in conn.execute("PRAGMA table_info(activity_log)").fetchall()]
    if "generation" not in al_columns:
        conn.execute("ALTER TABLE activity_log ADD COLUMN generation INTEGER DEFAULT 1")

    # MIGRATION: source column for activity_log - tracks where the event originated
    if "source" not in al_columns:
        conn.execute("ALTER TABLE activity_log ADD COLUMN source TEXT DEFAULT 'manual'")

    # Now create indexes after migrations ensure columns exist
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_price_history_product_id_gen
        ON price_history(product_id, generation)
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_activity_log_product_id_gen
        ON activity_log(product_id, generation)
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_activity_log_created_at
        ON activity_log(created_at DESC)
    """)

    # Single-row counter backing get_next_product_id(). Unlike scanning
    # products.product_id for the current max (the old approach), this
    # value only ever goes up - once a number is handed out it's gone for
    # good, even if that product is later deleted. Without this, deleting
    # the highest-numbered product would make its old ID look "available"
    # again to the next scan, and a brand new, unrelated product could end
    # up reusing an ID that already appears in price_history/activity_log
    # for something else entirely.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS id_counter (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            next_number INTEGER NOT NULL
        )
    """)

    # MIGRATION / SELF-REPAIR: always keep the counter ahead of every GTM
    # number ever used. The original migration only seeded a missing row;
    # on a fresh database that row was created before the initial Excel
    # import, leaving it at 1 even though the import loaded hundreds of IDs.
    counter_row = conn.execute(
        "SELECT next_number FROM id_counter WHERE id = 1"
    ).fetchone()
    max_num = _highest_historical_gtm_number(conn)
    if counter_row is None:
        conn.execute(
            "INSERT INTO id_counter (id, next_number) VALUES (1, ?)",
            (max_num + 1,),
        )
    elif counter_row["next_number"] <= max_num:
        conn.execute(
            "UPDATE id_counter SET next_number = ? WHERE id = 1",
            (max_num + 1,),
        )

    # MIGRATION: prevent two products from ever sharing the same business
    # Product ID going forward. Nothing in the original schema enforced
    # this - it's what let a reused/duplicate ID slip in silently (see the
    # id_counter repair note above). A blank product_id ('') is allowed to
    # repeat (multiple legacy rows may have never had one assigned), so
    # the unique index only applies to non-empty values via a partial
    # index - SQLite supports WHERE clauses on indexes for exactly this.
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_products_product_id_unique
        ON products(product_id)
        WHERE product_id != ''
    """)

    # Product IDs are looked up with spaces ignored, so the database must
    # enforce that same identity rule. Without this second index, both
    # "GTM - 0003" and "GTM-0003" can exist as separate rows even though
    # the public catalog and image paths treat them as the same product.
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_products_product_id_normalized
        ON products(REPLACE(LOWER(product_id), ' ', ''))
        WHERE TRIM(product_id) != ''
    """)

    # Sales-rep order list ("cart"). rep_name is required at submit time.
    # No customer name / login for now - kept intentionally simple.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_name TEXT NOT NULL,
            status TEXT DEFAULT 'New',
            outlet_id INTEGER,
            total_retail REAL DEFAULT 0,
            total_wholesale REAL DEFAULT 0,
            sales_team TEXT NOT NULL DEFAULT '',
            route_way TEXT NOT NULL DEFAULT '',
            visit_date TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    for column, definition in (
        ("sales_team", "TEXT NOT NULL DEFAULT ''"),
        ("route_way", "TEXT NOT NULL DEFAULT ''"),
        ("visit_date", "TEXT"),
    ):
        _ensure_column(conn, "orders", column, definition)

    # Managed list of sales reps (e.g. "T-1", "Myu Latt Aung"). Reps pick
    # from this list at order time - they can't type a free-text name.
    # Deactivating a rep (active=0) removes them from the picker for NEW
    # orders without touching past orders, which store the rep label as
    # a plain snapshot string on orders.rep_name (same pattern as product
    # name/price snapshots elsewhere in this app).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sales_reps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            active INTEGER DEFAULT 1,
            mobile_username TEXT,
            mobile_password_hash TEXT,
            mobile_token_hash TEXT,
            team TEXT NOT NULL DEFAULT ''
        )
    """)

    rep_columns = [row["name"] for row in conn.execute("PRAGMA table_info(sales_reps)").fetchall()]
    for column, definition in (
        ("mobile_username", "TEXT"),
        ("mobile_password_hash", "TEXT"),
        ("mobile_token_hash", "TEXT"),
        ("team", "TEXT NOT NULL DEFAULT ''"),
        ("mobile_device_name", "TEXT NOT NULL DEFAULT ''"),
        ("mobile_user_agent", "TEXT NOT NULL DEFAULT ''"),
        ("mobile_session_started_at", "TEXT"),
        ("mobile_last_seen_at", "TEXT"),
    ):
        if column not in rep_columns:
            conn.execute(f"ALTER TABLE sales_reps ADD COLUMN {column} {definition}")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS way_areas (
            way TEXT NOT NULL,
            day INTEGER NOT NULL CHECK(day BETWEEN 1 AND 6),
            areas TEXT NOT NULL DEFAULT '',
            fuel REAL,
            PRIMARY KEY (way, day)
        );
        CREATE TABLE IF NOT EXISTS way_rotation (
            team TEXT NOT NULL,
            week INTEGER NOT NULL CHECK(week BETWEEN 1 AND 4),
            way TEXT NOT NULL,
            PRIMARY KEY (team, week)
        );
        CREATE TABLE IF NOT EXISTS way_settings (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS way_seed_deleted (
            way TEXT PRIMARY KEY,
            deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS way_assignment_snapshot (
            snap_date TEXT NOT NULL,
            team TEXT NOT NULL,
            week INTEGER NOT NULL,
            way TEXT NOT NULL,
            rep_ids TEXT NOT NULL DEFAULT '[]',
            rep_names TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (snap_date, team)
        );
    """)
    _ensure_column(
        conn, "way_assignment_snapshot", "week", "INTEGER NOT NULL DEFAULT 1"
    )
    _way_seed(conn)
    _capture_way_day(conn, _way_local_date())

    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_sales_reps_mobile_username
        ON sales_reps(LOWER(mobile_username))
        WHERE mobile_username IS NOT NULL AND mobile_username != ''
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mobile_loadouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seller_id INTEGER NOT NULL,
            client_loadout_id TEXT NOT NULL,
            load_date TEXT NOT NULL,
            area TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'listed'
                CHECK (status IN ('listed', 'taken')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            taken_at TEXT,
            FOREIGN KEY (seller_id) REFERENCES sales_reps(id),
            UNIQUE (seller_id, client_loadout_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mobile_loadout_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            loadout_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            quantity REAL NOT NULL CHECK (quantity > 0),
            FOREIGN KEY (loadout_id) REFERENCES mobile_loadouts(id) ON DELETE CASCADE,
            FOREIGN KEY (product_pk) REFERENCES products(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mobile_pending_vouchers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seller_id INTEGER NOT NULL,
            mobile_order_id INTEGER REFERENCES mobile_pending_orders(id),
            client_voucher_id TEXT NOT NULL,
            catalog_snapshot_id TEXT NOT NULL,
            outlet_id INTEGER,
            outlet_name TEXT NOT NULL,
            area TEXT NOT NULL,
            redeliver_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'converting', 'converted', 'cancelled')),
            order_id INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (seller_id) REFERENCES sales_reps(id),
            FOREIGN KEY (outlet_id) REFERENCES outlets(id),
            FOREIGN KEY (order_id) REFERENCES orders(id),
            UNIQUE (seller_id, client_voucher_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mobile_pending_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seller_id INTEGER NOT NULL,
            area TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'closed')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            closed_at TEXT,
            FOREIGN KEY (seller_id) REFERENCES sales_reps(id)
        )
    """)
    _ensure_column(
        conn, "mobile_pending_vouchers", "mobile_order_id", "INTEGER"
    )
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_mobile_pending_orders_open
        ON mobile_pending_orders(seller_id, area) WHERE status = 'open'
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mobile_pending_voucher_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pending_voucher_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            tier TEXT NOT NULL CHECK (tier IN ('retail', 'wholesale')),
            unit_price REAL NOT NULL CHECK (unit_price >= 0),
            FOREIGN KEY (pending_voucher_id)
                REFERENCES mobile_pending_vouchers(id) ON DELETE CASCADE,
            FOREIGN KEY (product_pk) REFERENCES products(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messenger_shop_links (
            outlet_id INTEGER PRIMARY KEY,
            chat_user_id TEXT NOT NULL UNIQUE,
            subscribed INTEGER NOT NULL DEFAULT 1 CHECK (subscribed IN (0, 1)),
            linked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (outlet_id) REFERENCES outlets(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messenger_link_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            outlet_id INTEGER NOT NULL,
            code TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            used_by TEXT,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (outlet_id) REFERENCES outlets(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_messenger_link_codes_outlet
        ON messenger_link_codes(outlet_id, expires_at DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messenger_chat_sessions (
            chat_user_id TEXT PRIMARY KEY,
            outlet_id INTEGER NOT NULL,
            cart_json TEXT NOT NULL DEFAULT '[]',
            idempotency_key TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (outlet_id) REFERENCES outlets(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messenger_event_log (
            event_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mobile_pending_vouchers_seller_status "
        "ON mobile_pending_vouchers(seller_id, status, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mobile_pending_voucher_items_parent "
        "ON mobile_pending_voucher_items(pending_voucher_id, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mobile_loadouts_seller_date "
        "ON mobile_loadouts(seller_id, load_date, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mobile_loadout_items_loadout "
        "ON mobile_loadout_items(loadout_id, id)"
    )

    outlets_table_existed = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'outlets'"
    ).fetchone() is not None
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outlets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            area TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            shop_type TEXT,
            credit_limit REAL,
            lat REAL,
            lng REAL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS areas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE
        )
    """)
    conn.execute("""
        INSERT OR IGNORE INTO areas(name)
        SELECT DISTINCT TRIM(area) FROM outlets
        WHERE TRIM(COALESCE(area, '')) != ''
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS printer_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_key TEXT NOT NULL,
            device_key TEXT NOT NULL,
            name TEXT NOT NULL,
            connection TEXT NOT NULL CHECK(connection IN ('bluetooth', 'cable', 'network')),
            paper TEXT NOT NULL CHECK(paper IN ('a4', 'a5', 't58', 't80', 'custom')),
            width_mm INTEGER,
            is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_key, device_key, name)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_printer_profiles_user_device
        ON printer_profiles(user_key, device_key, is_default)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            outlet_id INTEGER NOT NULL UNIQUE,
            username TEXT NOT NULL COLLATE NOCASE UNIQUE,
            password_hash TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            session_version INTEGER NOT NULL DEFAULT 1,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (outlet_id) REFERENCES outlets(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auth_login_attempts (
            scope TEXT NOT NULL,
            username_key TEXT NOT NULL,
            ip_key TEXT NOT NULL,
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            locked_until REAL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (scope, username_key, ip_key)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auth_login_migrations (
            migration_key TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    auth_attempt_migration = conn.execute(
        "SELECT 1 FROM auth_login_migrations WHERE migration_key = ?",
        ("scoped-login-attempts-v1",),
    ).fetchone()
    if auth_attempt_migration is None:
        legacy_attempt_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(login_attempts)")
        }
        legacy_columns = {
            "scope", "username", "ip", "fails", "locked_until", "updated_at"
        }
        if legacy_columns <= legacy_attempt_columns:
            for row in conn.execute(
                """
                SELECT scope, username, ip, fails, locked_until, updated_at
                FROM login_attempts
                """
            ):
                username_key, ip_key = _login_attempt_keys(row["username"], row["ip"])
                conn.execute(
                    """
                    INSERT OR IGNORE INTO auth_login_attempts
                        (scope, username_key, ip_key, failed_attempts, locked_until, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(row["scope"] or "").strip().lower()[:32],
                        username_key,
                        ip_key,
                        max(0, int(row["fails"] or 0)),
                        _login_attempt_epoch(row["locked_until"]),
                        _login_attempt_epoch(row["updated_at"]) or time.time(),
                    ),
                )
        legacy_shop_attempts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            ("shop_login_attempts",),
        ).fetchone()
        if legacy_shop_attempts:
            conn.execute(
                """
                INSERT OR IGNORE INTO auth_login_attempts
                    (scope, username_key, ip_key, failed_attempts, locked_until, updated_at)
                SELECT 'shop', username_key, ip_key, failed_attempts, locked_until, updated_at
                FROM shop_login_attempts
                """
            )
        conn.execute(
            "INSERT INTO auth_login_migrations (migration_key) VALUES (?)",
            ("scoped-login-attempts-v1",),
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_shop_accounts_outlet ON shop_accounts(outlet_id)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_credentials (
            shop_account_id INTEGER PRIMARY KEY,
            credential_data BLOB NOT NULL,
            sign_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_used_at TEXT,
            FOREIGN KEY (shop_account_id) REFERENCES shop_accounts(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_account_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            session_version INTEGER NOT NULL,
            device_name TEXT,
            user_agent TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_used_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at REAL NOT NULL,
            revoked_at TEXT,
            FOREIGN KEY (shop_account_id) REFERENCES shop_accounts(id)
        )
    """)
    _ensure_column(conn, "shop_sessions", "device_name", "TEXT")
    _ensure_column(
        conn,
        "shop_sessions",
        "user_agent",
        "TEXT NOT NULL DEFAULT ''",
    )
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_shop_sessions_account
        ON shop_sessions(shop_account_id, session_version, expires_at)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_setup_tokens (
            token_hash TEXT PRIMARY KEY,
            shop_account_id INTEGER NOT NULL,
            expires_at REAL NOT NULL,
            used INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (shop_account_id) REFERENCES shop_accounts(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_webauthn_challenges (
            challenge_hash TEXT PRIMARY KEY,
            shop_account_id INTEGER NOT NULL,
            purpose TEXT NOT NULL CHECK (purpose IN ('login', 'registration')),
            state_json TEXT NOT NULL,
            setup_token_hash TEXT,
            expires_at REAL NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (shop_account_id) REFERENCES shop_accounts(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outlet_aliases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            outlet_id INTEGER NOT NULL,
            alias TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (outlet_id) REFERENCES outlets(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_outlet_aliases_outlet_id
        ON outlet_aliases(outlet_id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outlet_merge_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_outlet_id INTEGER NOT NULL,
            target_outlet_id INTEGER NOT NULL,
            source_name TEXT NOT NULL,
            source_profile_json TEXT NOT NULL,
            merged_by TEXT NOT NULL DEFAULT '',
            merged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_outlet_merge_log_target
        ON outlet_merge_log(target_outlet_id, id DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outlet_duplicate_decisions (
            outlet_a_id INTEGER NOT NULL,
            outlet_b_id INTEGER NOT NULL,
            decided_by TEXT NOT NULL DEFAULT '',
            decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (outlet_a_id, outlet_b_id),
            CHECK (outlet_a_id < outlet_b_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS outlet_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            outlet_id INTEGER NOT NULL,
            rep_id INTEGER,
            rep_name TEXT NOT NULL DEFAULT '',
            visit_type TEXT NOT NULL DEFAULT 'order',
            visited_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            order_id INTEGER UNIQUE,
            client_visit_id TEXT,
            note TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (outlet_id) REFERENCES outlets(id),
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id),
            FOREIGN KEY (order_id) REFERENCES orders(id)
        )
    """)
    visit_columns = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(outlet_visits)"
        ).fetchall()
    }
    for column in ("latitude", "longitude", "accuracy"):
        if column not in visit_columns:
            conn.execute(f"ALTER TABLE outlet_visits ADD COLUMN {column} REAL")
    for column, definition in (
        ("client_visit_id", "TEXT"),
        ("note", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in visit_columns:
            conn.execute(f"ALTER TABLE outlet_visits ADD COLUMN {column} {definition}")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_outlet_visits_mobile_id
        ON outlet_visits(rep_id, client_visit_id)
        WHERE client_visit_id IS NOT NULL
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outlet_visits_outlet_date ON outlet_visits(outlet_id, visited_at DESC)")

    # MIGRATION: orders.outlet_name didn't exist in earlier deploys.
    # CREATE TABLE IF NOT EXISTS above does nothing for an orders table
    # that already exists on a live database - so check for the column
    # explicitly and add it if missing, without touching existing rows.
    existing_columns = [row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()]
    if "outlet_name" not in existing_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN outlet_name TEXT DEFAULT ''")
    if "outlet_id" not in existing_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN outlet_id INTEGER")

    # MIGRATION: duplicate-submission guard. If a rep's connection drops
    # right as an order finishes submitting, or a retry/double-tap slips
    # past the client-side button-disable, this lets the server recognize
    # "I've already processed this exact submission" instead of creating
    # a second order.
    if "idempotency_key" not in existing_columns:
        conn.execute("ALTER TABLE orders ADD COLUMN idempotency_key TEXT DEFAULT NULL")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_idempotency_key ON orders(idempotency_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_outlet_id ON orders(outlet_id)")

    order_columns = [row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()]
    for column, definition in (
        ("rep_id", "INTEGER"),
        ("client_order_id", "TEXT"),
        ("catalog_snapshot_id", "TEXT"),
        ("price_mismatch", "INTEGER NOT NULL DEFAULT 0"),
        ("sync_received_at", "TEXT"),
        ("delivery_rep_id", "INTEGER"),
        ("invoice_discount", "REAL NOT NULL DEFAULT 0"),
        ("total_due", "REAL NOT NULL DEFAULT 0"),
        ("due_date", "TEXT"),
        ("shop_account_id", "INTEGER"),
        ("source", "TEXT NOT NULL DEFAULT 'staff'"),
        ("overstock", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in order_columns:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {column} {definition}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_shop_account ON orders(shop_account_id, id DESC)"
    )
    conn.execute("""
        UPDATE orders
        SET total_due = total_retail
        WHERE total_due = 0 AND COALESCE(total_retail, 0) > 0
    """)

    # Backfill structured outlet and order-visit records from historical
    # free-text order names. Ambiguous names remain unlinked rather than
    # being assigned to an arbitrary outlet.
    historical_orders = conn.execute("""
        SELECT id, rep_id, rep_name, outlet_name, created_at
        FROM orders
        WHERE outlet_id IS NULL AND TRIM(COALESCE(outlet_name, '')) != ''
    """).fetchall() if not outlets_table_existed else []
    for order in historical_orders:
        outlet_id = _resolve_outlet_id(conn, order["outlet_name"])
        if outlet_id is None:
            continue
        conn.execute("UPDATE orders SET outlet_id = ? WHERE id = ?", (outlet_id, order["id"]))
        conn.execute("""
            INSERT OR IGNORE INTO outlet_visits
                (outlet_id, rep_id, rep_name, visit_type, visited_at, order_id)
            VALUES (?, ?, ?, 'order', ?, ?)
        """, (outlet_id, order["rep_id"], order["rep_name"], order["created_at"], order["id"]))

    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_rep_client_order
        ON orders(rep_id, client_order_id)
        WHERE rep_id IS NOT NULL AND client_order_id IS NOT NULL AND client_order_id != ''
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS catalog_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Each line item snapshots the product name + price AT ORDER TIME, so
    # editing a product's price later never rewrites history of what was
    # actually ordered/sold.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            product_pk INTEGER,
            product_generation INTEGER,
            product_id TEXT,
            product_name TEXT,
            unit_retail REAL,
            unit_wholesale REAL,
            quantity INTEGER,
            line_retail REAL,
            line_wholesale REAL,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_order_items_order_id
        ON order_items(order_id)
    """)
    order_item_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(order_items)").fetchall()
    }
    for column, definition in (
        ("product_pk", "INTEGER"),
        ("product_generation", "INTEGER"),
        ("selected_tier", "TEXT NOT NULL DEFAULT 'retail'"),
        ("unit_price", "REAL NOT NULL DEFAULT 0"),
        ("line_discount", "REAL NOT NULL DEFAULT 0"),
        ("actual_base_snapshot", "REAL"),
        ("base_price_snapshot", "REAL"),
    ):
        if column not in order_item_columns:
            conn.execute(f"ALTER TABLE order_items ADD COLUMN {column} {definition}")
            order_item_columns.add(column)
    conn.execute("""
        UPDATE order_items
        SET unit_price = COALESCE(unit_retail, 0)
        WHERE unit_price = 0 AND COALESCE(unit_retail, 0) != 0
    """)
    conn.execute("""
        UPDATE order_items
        SET product_pk = (
                SELECT p.id FROM products p
                WHERE p.product_id = order_items.product_id
                  AND p.generation = 1
            ),
            product_generation = 1
        WHERE product_pk IS NULL
          AND EXISTS (
              SELECT 1 FROM products p
              WHERE p.product_id = order_items.product_id
                AND p.generation = 1
          )
    """)
    conn.execute("""
        UPDATE order_items
        SET actual_base_snapshot = (
            SELECT CASE
                WHEN EXISTS (
                    SELECT 1
                    FROM price_history ph
                    JOIN orders o ON o.id = order_items.order_id
                    WHERE ph.product_id = order_items.product_id
                      AND ph.generation = COALESCE(order_items.product_generation, 1)
                      AND datetime(ph.changed_at) = datetime(o.created_at)
                ) THEN NULL
                WHEN EXISTS (
                    SELECT 1
                    FROM price_history ph
                    JOIN orders o ON o.id = order_items.order_id
                    WHERE ph.product_id = order_items.product_id
                      AND ph.generation = COALESCE(order_items.product_generation, 1)
                      AND datetime(ph.changed_at) < datetime(o.created_at)
                ) THEN (
                    SELECT ph.new_actual_base
                    FROM price_history ph
                    JOIN orders o ON o.id = order_items.order_id
                    WHERE ph.product_id = order_items.product_id
                      AND ph.generation = COALESCE(order_items.product_generation, 1)
                      AND datetime(ph.changed_at) < datetime(o.created_at)
                    ORDER BY datetime(ph.changed_at) DESC, ph.id DESC
                    LIMIT 1
                )
                ELSE (
                    SELECT ph.old_actual_base
                    FROM price_history ph
                    JOIN orders o ON o.id = order_items.order_id
                    WHERE ph.product_id = order_items.product_id
                      AND ph.generation = COALESCE(order_items.product_generation, 1)
                      AND datetime(ph.changed_at) > datetime(o.created_at)
                    ORDER BY datetime(ph.changed_at), ph.id
                    LIMIT 1
                )
            END
        )
        WHERE actual_base_snapshot IS NULL
          AND EXISTS (
              SELECT 1 FROM price_history ph
              WHERE ph.product_id = order_items.product_id
                AND ph.generation = COALESCE(order_items.product_generation, 1)
                AND (ph.old_actual_base IS NOT NULL OR ph.new_actual_base IS NOT NULL)
          )
    """)

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS order_risk_marks (
            order_item_id INTEGER PRIMARY KEY,
            order_id INTEGER NOT NULL,
            actual_base REAL NOT NULL,
            marked_by TEXT NOT NULL DEFAULT '',
            marked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_order_risk_marks_order
            ON order_risk_marks(order_id);
        CREATE TABLE IF NOT EXISTS price_review_marks (
            product_pk INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            actual_base REAL,
            marked_by TEXT NOT NULL DEFAULT '',
            marked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(product_pk, generation)
        );
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            amount REAL NOT NULL CHECK (amount > 0),
            paid_on TEXT NOT NULL,
            method TEXT NOT NULL DEFAULT 'cash',
            reference TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_order_payments_order_date
        ON order_payments(order_id, paid_on, id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_payment_promises (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            promised_on TEXT NOT NULL,
            amount REAL NOT NULL CHECK (amount > 0),
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_order_payment_promises_order
        ON order_payment_promises(order_id, id DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_collection_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            reminded_on TEXT NOT NULL,
            method TEXT NOT NULL DEFAULT 'phone',
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_order_collection_reminders_order
        ON order_collection_reminders(order_id, id DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_edit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            actor TEXT NOT NULL DEFAULT '',
            before_json TEXT NOT NULL,
            after_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_review_state (
            source TEXT NOT NULL,
            source_id INTEGER NOT NULL,
            handled_by TEXT NOT NULL,
            handled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (source, source_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staff_notification_state (
            staff_key TEXT PRIMARY KEY,
            last_order_edit_id INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_order_edit_log_order
        ON order_edit_log(order_id, id DESC)
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            rep_id INTEGER NOT NULL,
            client_attempt_id TEXT NOT NULL,
            result TEXT NOT NULL CHECK (result IN ('delivered', 'failed')),
            failure_reason TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            cash_collected REAL NOT NULL DEFAULT 0 CHECK (cash_collected >= 0),
            latitude REAL,
            longitude REAL,
            accuracy REAL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (order_id) REFERENCES orders(id),
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id),
            UNIQUE (rep_id, client_attempt_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_gps_reviews (
            attempt_id INTEGER PRIMARY KEY,
            reviewed_by TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (attempt_id) REFERENCES delivery_attempts(id)
        )
    """)
    _ensure_column(conn, "delivery_attempts", "stock_location_id", "INTEGER NOT NULL DEFAULT 1")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            rep_id INTEGER NOT NULL,
            stock_location_id INTEGER NOT NULL DEFAULT 1,
            assigned_by TEXT NOT NULL DEFAULT '',
            assigned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            FOREIGN KEY (order_id) REFERENCES orders(id),
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id)
        )
    """)
    _ensure_column(conn, "delivery_assignments", "stock_location_id", "INTEGER NOT NULL DEFAULT 1")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_assignment_active_order
        ON delivery_assignments(order_id) WHERE active = 1
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_attempt_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id INTEGER NOT NULL,
            order_item_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL,
            quantity REAL NOT NULL CHECK (quantity > 0),
            FOREIGN KEY (attempt_id) REFERENCES delivery_attempts(id),
            FOREIGN KEY (order_item_id) REFERENCES order_items(id),
            FOREIGN KEY (product_pk) REFERENCES products(id),
            UNIQUE (attempt_id, order_item_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_handovers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_id INTEGER NOT NULL,
            handover_date TEXT NOT NULL,
            client_handover_id TEXT NOT NULL,
            declared_cash REAL NOT NULL CHECK (declared_cash >= 0),
            received_cash REAL,
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'verified')),
            verified_by TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            verified_at TEXT,
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id),
            UNIQUE (rep_id, client_handover_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_handover_items (
            handover_id INTEGER NOT NULL,
            attempt_id INTEGER NOT NULL UNIQUE,
            amount REAL NOT NULL CHECK (amount > 0),
            PRIMARY KEY (handover_id, attempt_id),
            FOREIGN KEY (handover_id) REFERENCES delivery_handovers(id),
            FOREIGN KEY (attempt_id) REFERENCES delivery_attempts(id)
        )
    """)

    # MIGRATION: description field for the product detail page. Free text,
    # optional - blank by default. Burmese (or any Unicode text) needs no
    # special handling in SQLite/Python, so this is just a plain TEXT column.
    product_columns = [row["name"] for row in conn.execute("PRAGMA table_info(products)").fetchall()]
    if "description" not in product_columns:
        conn.execute("ALTER TABLE products ADD COLUMN description TEXT DEFAULT ''")

    # MIGRATION: supplier field. Internal-only (never shown on the public
    # catalog or product detail page) - used to pull supplier alongside
    # price data via /api/prices for inventory automation. Same
    # "ALTER TABLE if missing" pattern as description above, so existing
    # rows on the live DB get a safe '' default instead of breaking.
    if "supplier" not in product_columns:
        conn.execute("ALTER TABLE products ADD COLUMN supplier TEXT DEFAULT ''")

    # MIGRATION: has_image flag for the admin form and gallery image state.
    # This is a boolean-like field on the database row; the actual image
    # file still lives on disk in static/product-images/ and is resolved by
    # Product ID at runtime instead of stored in the DB.
    if "has_image" not in product_columns:
        conn.execute("ALTER TABLE products ADD COLUMN has_image BOOLEAN DEFAULT 0")

    # Web Push subscriptions - one row per device that's opted in to
    # phone/desktop notifications-tray alerts. No login/per-user concept
    # here either (same as LAST_SEEN_ACTIVITY_KEY), so a "subscriber" is
    # just an endpoint URL + the two keys the browser handed us; the
    # endpoint itself is what's unique, not any person. ON CONFLICT
    # upsert (used by add_push_subscription) covers the case where a
    # browser's push subscription rotates its keys but keeps the same
    # endpoint - not supposed to happen per spec, but cheap to be safe.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            user_key TEXT NOT NULL DEFAULT '',
            user_label TEXT NOT NULL DEFAULT '',
            device_name TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT '',
            last_seen_at TEXT
        )
    """)
    for column, definition in (
        ("user_key", "TEXT NOT NULL DEFAULT ''"),
        ("user_label", "TEXT NOT NULL DEFAULT ''"),
        ("device_name", "TEXT NOT NULL DEFAULT ''"),
        ("user_agent", "TEXT NOT NULL DEFAULT ''"),
        ("last_seen_at", "TEXT"),
    ):
        _ensure_column(conn, "push_subscriptions", column, definition)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS push_delivery_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subscription_id INTEGER,
            user_label TEXT NOT NULL DEFAULT '',
            device_name TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL CHECK (outcome IN ('sent', 'failed')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_push_delivery_history_created
        ON push_delivery_history(created_at DESC, id DESC)
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_locations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
            parent_location_id INTEGER,
            kind TEXT NOT NULL DEFAULT 'warehouse'
                CHECK (kind IN ('warehouse', 'warehouse_shop')),
            classification TEXT NOT NULL DEFAULT 'sub_warehouse',
            city TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            land_width REAL,
            land_length REAL,
            building_width REAL,
            building_length REAL,
            floors TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    _ensure_column(conn, "stock_locations", "parent_location_id", "INTEGER")
    _ensure_column(
        conn, "stock_locations", "kind",
        "TEXT NOT NULL DEFAULT 'warehouse'",
    )
    for column, definition in (
        ("classification", "TEXT NOT NULL DEFAULT 'sub_warehouse'"),
        ("city", "TEXT NOT NULL DEFAULT ''"),
        ("note", "TEXT NOT NULL DEFAULT ''"),
        ("land_width", "REAL"),
        ("land_length", "REAL"),
        ("building_width", "REAL"),
        ("building_length", "REAL"),
        ("floors", "TEXT NOT NULL DEFAULT ''"),
        ("active", "INTEGER NOT NULL DEFAULT 1"),
    ):
        _ensure_column(conn, "stock_locations", column, definition)
    conn.execute("""
        INSERT OR IGNORE INTO stock_locations
            (id, name, is_default, classification)
        VALUES (1, 'Main warehouse', 1, 'main_warehouse')
    """)
    conn.execute("""
        UPDATE stock_locations
        SET classification = CASE
            WHEN is_default = 1 THEN 'main_warehouse'
            WHEN kind = 'warehouse_shop' THEN 'warehouse_shop'
            ELSE 'sub_warehouse'
        END
        WHERE classification IS NULL OR classification = ''
           OR classification = 'sub_warehouse' AND is_default = 1
           OR classification = 'sub_warehouse' AND kind = 'warehouse_shop'
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staff_user_stock_locations (
            staff_user_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            is_home INTEGER NOT NULL DEFAULT 0 CHECK (is_home IN (0, 1)),
            PRIMARY KEY (staff_user_id, location_id),
            FOREIGN KEY (staff_user_id) REFERENCES staff_users(id) ON DELETE CASCADE,
            FOREIGN KEY (location_id) REFERENCES stock_locations(id) ON DELETE CASCADE
        )
    """)
    _ensure_column(
        conn,
        "staff_user_stock_locations",
        "is_home",
        "INTEGER NOT NULL DEFAULT 0",
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staff_location_migrations (
            migration_key TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    migration = conn.execute(
        "SELECT 1 FROM staff_location_migrations WHERE migration_key = ?",
        ("seed-main-for-existing-staff-v1",),
    ).fetchone()
    if migration is None:
        main_location = conn.execute(
            "SELECT id FROM stock_locations WHERE is_default = 1 ORDER BY id LIMIT 1"
        ).fetchone()
        if main_location:
            conn.execute(
                """
                INSERT OR IGNORE INTO staff_user_stock_locations
                    (staff_user_id, location_id)
                SELECT users.id, ?
                FROM staff_users users
                JOIN roles ON roles.id = users.role_id
                WHERE roles.name NOT IN ('owner', 'finance')
                """,
                (main_location["id"],),
            )
        conn.execute(
            "INSERT INTO staff_location_migrations (migration_key) VALUES (?)",
            ("seed-main-for-existing-staff-v1",),
        )
    home_migration = conn.execute(
        "SELECT 1 FROM staff_location_migrations WHERE migration_key = ?",
        ("seed-home-stock-location-v1",),
    ).fetchone()
    if home_migration is None:
        conn.execute(
            """
            UPDATE staff_user_stock_locations AS assignments
            SET is_home = 1
            WHERE location_id = (
                SELECT candidates.location_id
                FROM staff_user_stock_locations AS candidates
                JOIN stock_locations locations
                  ON locations.id = candidates.location_id
                 AND locations.active = 1
                WHERE candidates.staff_user_id = assignments.staff_user_id
                ORDER BY locations.is_default DESC, candidates.location_id
                LIMIT 1
            )
            """
        )
        conn.execute(
            "INSERT INTO staff_location_migrations (migration_key) VALUES (?)",
            ("seed-home-stock-location-v1",),
        )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_staff_user_one_home_location
        ON staff_user_stock_locations(staff_user_id)
        WHERE is_home = 1
        """
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_balances (
            product_pk INTEGER NOT NULL,
            location_id INTEGER NOT NULL DEFAULT 1,
            quantity REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (product_pk, location_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_display_balances (
            product_pk INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            quantity REAL NOT NULL DEFAULT 0 CHECK (quantity >= 0),
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (product_pk, location_id),
            FOREIGN KEY (product_pk) REFERENCES products(id),
            FOREIGN KEY (location_id) REFERENCES stock_locations(id)
        )
    """)
    if "location_id" not in {
        row["name"] for row in conn.execute("PRAGMA table_info(stock_balances)").fetchall()
    }:
        conn.execute("ALTER TABLE stock_balances RENAME TO stock_balances_legacy")
        conn.execute("""
            CREATE TABLE stock_balances (
                product_pk INTEGER NOT NULL,
                location_id INTEGER NOT NULL DEFAULT 1,
                quantity REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (product_pk, location_id)
            )
        """)
        conn.execute("""
            INSERT INTO stock_balances (product_pk, location_id, quantity, updated_at)
            SELECT product_pk, 1, quantity, updated_at FROM stock_balances_legacy
        """)
        conn.execute("DROP TABLE stock_balances_legacy")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_pk INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            generation INTEGER NOT NULL DEFAULT 1,
            location_id INTEGER NOT NULL DEFAULT 1,
            delta REAL NOT NULL CHECK (delta != 0),
            balance_after REAL NOT NULL CHECK (balance_after >= 0),
            zone TEXT NOT NULL DEFAULT 'warehouse'
                CHECK (zone IN ('warehouse', 'display')),
            movement_type TEXT NOT NULL,
            reference TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    _ensure_column(conn, "stock_movements", "location_id", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(
        conn, "stock_movements", "zone",
        "TEXT NOT NULL DEFAULT 'warehouse'",
    )
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_stock_movements_product_time
        ON stock_movements(product_pk, id DESC)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_stock_movements_location_time
        ON stock_movements(location_id, id DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_code TEXT NOT NULL UNIQUE,
            from_location_id INTEGER NOT NULL,
            to_location_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'loading', 'transit', 'partial',
                                  'arrived', 'returned', 'cancelled')),
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            sent_at TEXT,
            arrived_at TEXT,
            returned_at TEXT,
            FOREIGN KEY (from_location_id) REFERENCES stock_locations(id),
            FOREIGN KEY (to_location_id) REFERENCES stock_locations(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_transfer_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL,
            product_id TEXT NOT NULL DEFAULT '',
            product_name TEXT NOT NULL DEFAULT '',
            unit TEXT NOT NULL DEFAULT '',
            quantity REAL NOT NULL,
            received_quantity REAL NOT NULL DEFAULT 0,
            shortage_quantity REAL NOT NULL DEFAULT 0,
            base_product_pk INTEGER NOT NULL,
            pack_factor REAL NOT NULL DEFAULT 1,
            batch_allocations_json TEXT NOT NULL DEFAULT '[]',
            FOREIGN KEY (transfer_id) REFERENCES stock_transfers(id),
            FOREIGN KEY (product_pk) REFERENCES products(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_transfer_shortages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_item_id INTEGER NOT NULL,
            quantity REAL NOT NULL,
            kind TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (transfer_item_id) REFERENCES stock_transfer_items(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_loss_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            stock_movement_id INTEGER NOT NULL UNIQUE,
            location_id INTEGER NOT NULL,
            place_id INTEGER,
            quantity REAL NOT NULL CHECK (quantity > 0),
            kind TEXT NOT NULL CHECK (kind IN ('damage', 'loss', 'expiry')),
            reason TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (stock_movement_id) REFERENCES stock_movements(id),
            FOREIGN KEY (location_id) REFERENCES stock_locations(id)
        )
    """)
    _ensure_column(conn, "stock_loss_records", "place_id", "INTEGER")
    _ensure_column(conn, "stock_movements", "place_id", "INTEGER")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_storage_places (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            location_id INTEGER NOT NULL,
            parent_id INTEGER,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'zone'
                CHECK (kind IN ('inside', 'outside', 'floor', 'zone', 'block',
                                'section', 'row', 'line', 'shelf')),
            note TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (location_id) REFERENCES stock_locations(id),
            FOREIGN KEY (parent_id) REFERENCES stock_storage_places(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_place_balances (
            place_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            quantity REAL NOT NULL DEFAULT 0 CHECK (quantity >= 0),
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (place_id, product_pk),
            FOREIGN KEY (place_id) REFERENCES stock_storage_places(id),
            FOREIGN KEY (product_pk) REFERENCES products(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_place_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            location_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            quantity REAL NOT NULL CHECK (quantity > 0),
            from_place_id INTEGER,
            to_place_id INTEGER,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (location_id) REFERENCES stock_locations(id),
            FOREIGN KEY (product_pk) REFERENCES products(id),
            FOREIGN KEY (from_place_id) REFERENCES stock_storage_places(id),
            FOREIGN KEY (to_place_id) REFERENCES stock_storage_places(id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_transfers_locations_status "
        "ON stock_transfers(status, from_location_id, to_location_id, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_losses_location_time "
        "ON stock_loss_records(location_id, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_places_location_parent "
        "ON stock_storage_places(location_id, active, parent_id, name)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_place_balances_product "
        "ON stock_place_balances(product_pk, place_id)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_counts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            count_date TEXT NOT NULL,
            location_id INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved')),
            created_by TEXT NOT NULL DEFAULT '',
            approved_by TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            approved_at TEXT
        )
    """)
    _ensure_column(conn, "stock_counts", "location_id", "INTEGER NOT NULL DEFAULT 1")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_count_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            count_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            unit TEXT NOT NULL DEFAULT '',
            book_quantity REAL NOT NULL DEFAULT 0,
            counted_quantity REAL,
            UNIQUE (count_id, product_pk)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_stock_count_lines_count
        ON stock_count_lines(count_id, product_id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_code TEXT NOT NULL UNIQUE,
            supplier TEXT NOT NULL,
            invoice_number TEXT NOT NULL DEFAULT '',
            order_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'partial', 'received', 'cancelled')),
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            received_at TEXT,
            extra_cost REAL NOT NULL DEFAULT 0,
            extra_note TEXT NOT NULL DEFAULT '',
            fx_currency TEXT,
            fx_amount REAL,
            fx_rate REAL,
            checked_by TEXT,
            checked_at TEXT
        )
    """)
    purchase_order_columns = [
        row["name"]
        for row in conn.execute("PRAGMA table_info(purchase_orders)").fetchall()
    ]
    for column, definition in (
        ("extra_cost", "REAL NOT NULL DEFAULT 0"),
        ("extra_note", "TEXT NOT NULL DEFAULT ''"),
        ("fx_currency", "TEXT"),
        ("fx_amount", "REAL"),
        ("fx_rate", "REAL"),
        ("checked_by", "TEXT"),
        ("checked_at", "TEXT"),
        ("location_id", "INTEGER NOT NULL DEFAULT 1"),
    ):
        if column not in purchase_order_columns:
            conn.execute(f"ALTER TABLE purchase_orders ADD COLUMN {column} {definition}")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            purchase_order_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            generation INTEGER NOT NULL DEFAULT 1,
            ordered_quantity REAL NOT NULL CHECK (ordered_quantity > 0),
            cancelled_quantity REAL NOT NULL DEFAULT 0
                CHECK (cancelled_quantity >= 0 AND cancelled_quantity <= ordered_quantity),
            unit_cost REAL NOT NULL DEFAULT 0 CHECK (unit_cost >= 0),
            received_quantity REAL NOT NULL DEFAULT 0
                CHECK (received_quantity >= 0 AND received_quantity <= ordered_quantity),
            request_line_id INTEGER,
            UNIQUE (purchase_order_id, product_pk)
        )
    """)
    purchase_order_item_columns = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(purchase_order_items)"
        ).fetchall()
    }
    if "request_line_id" not in purchase_order_item_columns:
        conn.execute(
            "ALTER TABLE purchase_order_items ADD COLUMN request_line_id INTEGER"
        )
    if "cancelled_quantity" not in purchase_order_item_columns:
        conn.execute(
            """
            ALTER TABLE purchase_order_items
            ADD COLUMN cancelled_quantity REAL NOT NULL DEFAULT 0
            """
        )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_order_line_cancellations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cancellation_id INTEGER NOT NULL,
            purchase_order_item_id INTEGER NOT NULL,
            quantity REAL NOT NULL CHECK (quantity > 0),
            FOREIGN KEY (cancellation_id)
                REFERENCES purchase_request_line_cancellations(id),
            FOREIGN KEY (purchase_order_item_id)
                REFERENCES purchase_order_items(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_order_items_order
        ON purchase_order_items(purchase_order_id, product_id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_receipt_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            purchase_order_item_id INTEGER NOT NULL,
            purchase_order_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            quantity REAL NOT NULL CHECK (quantity > 0),
            expiry_date TEXT,
            received_by TEXT NOT NULL DEFAULT '',
            received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (purchase_order_item_id) REFERENCES purchase_order_items(id),
            FOREIGN KEY (purchase_order_id) REFERENCES purchase_orders(id)
        )
    """)
    _ensure_column(
        conn, "purchase_receipt_batches",
        "stock_location_id", "INTEGER NOT NULL DEFAULT 1",
    )
    _ensure_column(conn, "purchase_receipt_batches", "stock_pack_factor", "REAL")
    conn.execute("""
        UPDATE purchase_receipt_batches
        SET stock_location_id = COALESCE(
            (SELECT location_id FROM purchase_orders
             WHERE purchase_orders.id = purchase_receipt_batches.purchase_order_id),
            1
        )
    """)
    conn.execute("""
        UPDATE purchase_receipt_batches
        SET stock_pack_factor = COALESCE((
            SELECT CASE WHEN p.pool_id IS NOT NULL AND p.pool_id != p.id
                        THEN p.pack_factor ELSE 1 END
            FROM products p
            WHERE p.id = purchase_receipt_batches.product_pk
        ), 1)
        WHERE stock_pack_factor IS NULL
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_batch_balances (
            batch_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            remaining_base_quantity REAL NOT NULL DEFAULT 0
                CHECK (remaining_base_quantity >= 0),
            PRIMARY KEY (batch_id, location_id),
            FOREIGN KEY (batch_id) REFERENCES purchase_receipt_batches(id),
            FOREIGN KEY (location_id) REFERENCES stock_locations(id)
        )
    """)
    conn.execute("""
        INSERT OR IGNORE INTO stock_batch_balances
            (batch_id, location_id, remaining_base_quantity)
        SELECT id, stock_location_id,
               quantity * COALESCE(stock_pack_factor, 1)
        FROM purchase_receipt_batches
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_stock_batch_balances_location
        ON stock_batch_balances(location_id, batch_id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_display_batch_balances (
            batch_id INTEGER NOT NULL,
            location_id INTEGER NOT NULL,
            remaining_base_quantity REAL NOT NULL DEFAULT 0
                CHECK (remaining_base_quantity >= 0),
            PRIMARY KEY (batch_id, location_id),
            FOREIGN KEY (batch_id) REFERENCES purchase_receipt_batches(id),
            FOREIGN KEY (location_id) REFERENCES stock_locations(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_stock_display_batch_balances_location
        ON stock_display_batch_balances(location_id, batch_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_receipt_batches_expiry
        ON purchase_receipt_batches(expiry_date, product_id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_code TEXT NOT NULL UNIQUE,
            supplier TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('demand', 'direct')),
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'partial', 'done', 'closed', 'cancelled', 'merged')),
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            closed_by TEXT,
            closed_at TEXT,
            cancel_reason TEXT,
            cancelled_by TEXT,
            merged_into_id INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_request_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL DEFAULT 1,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            quantity REAL NOT NULL CHECK (quantity > 0),
            UNIQUE (request_id, product_pk)
        )
    """)
    _ensure_column(
        conn,
        "purchase_request_lines",
        "cancelled_quantity",
        "REAL NOT NULL DEFAULT 0",
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_request_shipments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            shipment_date TEXT NOT NULL,
            transport_method TEXT NOT NULL,
            transport_detail TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            submission_token TEXT NOT NULL UNIQUE
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_request_shipment_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shipment_id INTEGER NOT NULL,
            request_line_id INTEGER NOT NULL,
            quantity REAL NOT NULL CHECK (quantity > 0),
            FOREIGN KEY (shipment_id) REFERENCES purchase_request_shipments(id),
            FOREIGN KEY (request_line_id) REFERENCES purchase_request_lines(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_request_line_cancellations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            request_line_id INTEGER NOT NULL,
            quantity REAL NOT NULL CHECK (quantity > 0),
            reason TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            submission_token TEXT NOT NULL UNIQUE,
            FOREIGN KEY (request_line_id) REFERENCES purchase_request_lines(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_request_shipments_request
        ON purchase_request_shipments(request_id, shipment_date, id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_request_shipment_lines_line
        ON purchase_request_shipment_lines(request_line_id, shipment_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_request_cancellations_line
        ON purchase_request_line_cancellations(request_line_id, id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_request_lines_request
        ON purchase_request_lines(request_id, product_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_request_status_supplier
        ON purchase_requests(status, supplier, kind)
    """)
    purchase_order_columns = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(purchase_orders)"
        ).fetchall()
    }
    if "request_id" not in purchase_order_columns:
        conn.execute("ALTER TABLE purchase_orders ADD COLUMN request_id INTEGER")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS supplier_settlements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            settlement_code TEXT NOT NULL UNIQUE,
            purchase_order_id INTEGER NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'sent', 'confirmed', 'paid')),
            adjust REAL NOT NULL DEFAULT 0,
            adjust_note TEXT NOT NULL DEFAULT '',
            figures_json TEXT,
            final_amount REAL,
            prepared_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            sent_at TEXT,
            confirmed_at TEXT,
            paid_at TEXT,
            pay_method TEXT,
            pay_ref TEXT NOT NULL DEFAULT '',
            paid_by TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS supplier_settlement_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            settlement_id INTEGER NOT NULL,
            payment_date TEXT NOT NULL,
            amount_ks REAL NOT NULL,
            method TEXT NOT NULL DEFAULT 'cash',
            reference TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            foreign_amount REAL,
            currency TEXT NOT NULL DEFAULT '',
            fx_rate REAL,
            paid_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            submission_token TEXT NOT NULL UNIQUE,
            legacy_settlement_id INTEGER UNIQUE,
            FOREIGN KEY (settlement_id) REFERENCES supplier_settlements(id)
        )
    """)
    _ensure_column(
        conn,
        "supplier_settlement_payments",
        "source_prepayment_id",
        "INTEGER",
    )
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_settlement_source_prepayment
        ON supplier_settlement_payments(source_prepayment_id)
        WHERE source_prepayment_id IS NOT NULL
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_supplier_settlement_payments_settlement
        ON supplier_settlement_payments(settlement_id, payment_date, id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_order_prepayments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            purchase_order_id INTEGER NOT NULL,
            payment_date TEXT NOT NULL,
            amount_ks REAL NOT NULL,
            method TEXT NOT NULL DEFAULT 'cash',
            reference TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            foreign_amount REAL,
            currency TEXT NOT NULL DEFAULT '',
            fx_rate REAL,
            paid_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            submission_token TEXT NOT NULL UNIQUE,
            settlement_payment_id INTEGER UNIQUE,
            FOREIGN KEY (purchase_order_id) REFERENCES purchase_orders(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_purchase_order_prepayments_order
        ON purchase_order_prepayments(purchase_order_id, payment_date, id)
    """)
    conn.execute("""
        INSERT OR IGNORE INTO supplier_settlement_payments
            (settlement_id, payment_date, amount_ks, method, reference, paid_by,
             created_at, submission_token, legacy_settlement_id)
        SELECT id, paid_at, COALESCE(final_amount, 0),
               COALESCE(pay_method, 'other'), COALESCE(pay_ref, ''),
               COALESCE(paid_by, ''), COALESCE(paid_at, CURRENT_TIMESTAMP),
               'legacy-settlement-' || id, id
        FROM supplier_settlements
        WHERE status = 'paid' AND paid_at IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM supplier_settlement_payments sp
              WHERE sp.legacy_settlement_id = supplier_settlements.id
          )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS supplier_settlement_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            settlement_id INTEGER NOT NULL,
            adjustment_date TEXT NOT NULL,
            amount REAL NOT NULL,
            reason TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            submission_token TEXT NOT NULL UNIQUE,
            legacy_settlement_id INTEGER UNIQUE,
            FOREIGN KEY (settlement_id) REFERENCES supplier_settlements(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_supplier_settlement_adjustments_settlement
        ON supplier_settlement_adjustments(settlement_id, adjustment_date, id)
    """)
    _ensure_column(
        conn,
        "supplier_settlement_adjustments",
        "source_request_adjustment_id",
        "INTEGER",
    )
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_settlement_request_adjustment
        ON supplier_settlement_adjustments(source_request_adjustment_id)
        WHERE source_request_adjustment_id IS NOT NULL
    """)
    conn.execute("""
        INSERT OR IGNORE INTO supplier_settlement_adjustments
            (settlement_id, adjustment_date, amount, reason, created_by,
             created_at, submission_token, legacy_settlement_id)
        SELECT id, substr(created_at, 1, 10), adjust, adjust_note,
               prepared_by, COALESCE(created_at, CURRENT_TIMESTAMP),
               'legacy-adjustment-' || id, id
        FROM supplier_settlements
        WHERE (COALESCE(adjust, 0) != 0 OR COALESCE(adjust_note, '') != '')
          AND NOT EXISTS (
              SELECT 1 FROM supplier_settlement_adjustments sa
              WHERE sa.legacy_settlement_id = supplier_settlements.id
          )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS supplier_returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            return_code TEXT NOT NULL UNIQUE,
            settlement_id INTEGER NOT NULL,
            purchase_order_id INTEGER NOT NULL,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL DEFAULT 1,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            location_id INTEGER NOT NULL DEFAULT 1,
            quantity REAL NOT NULL CHECK (quantity > 0),
            cost REAL NOT NULL CHECK (cost >= 0),
            reason TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    _ensure_column(
        conn, "supplier_returns",
        "expiry_allocations_json", "TEXT NOT NULL DEFAULT '[]'",
    )
    _ensure_column(conn, "supplier_returns", "location_id", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "supplier_returns", "source_request_return_id", "INTEGER")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_return_request_return
        ON supplier_returns(source_request_return_id)
        WHERE source_request_return_id IS NOT NULL
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_supplier_returns_settlement
        ON supplier_returns(settlement_id, id)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_request_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            purchase_order_id INTEGER NOT NULL,
            adjustment_date TEXT NOT NULL,
            amount REAL NOT NULL,
            reason TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            submission_token TEXT NOT NULL UNIQUE,
            FOREIGN KEY (request_id) REFERENCES purchase_requests(id),
            FOREIGN KEY (purchase_order_id) REFERENCES purchase_orders(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS purchase_request_returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            purchase_order_id INTEGER NOT NULL,
            purchase_order_item_id INTEGER NOT NULL,
            return_date TEXT NOT NULL,
            quantity REAL NOT NULL CHECK (quantity > 0),
            cost REAL NOT NULL CHECK (cost >= 0),
            reason TEXT NOT NULL,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            location_id INTEGER NOT NULL,
            expiry_allocations_json TEXT NOT NULL DEFAULT '[]',
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            submission_token TEXT NOT NULL UNIQUE,
            settlement_return_id INTEGER UNIQUE,
            FOREIGN KEY (request_id) REFERENCES purchase_requests(id),
            FOREIGN KEY (purchase_order_id) REFERENCES purchase_orders(id),
            FOREIGN KEY (purchase_order_item_id) REFERENCES purchase_order_items(id)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS product_returns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER,
            product_pk INTEGER NOT NULL,
            product_generation INTEGER NOT NULL DEFAULT 1,
            product_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT '',
            location_id INTEGER NOT NULL DEFAULT 1,
            quantity REAL NOT NULL CHECK (quantity > 0),
            kind TEXT NOT NULL CHECK (kind IN ('good', 'damaged')),
            reason TEXT NOT NULL,
            amount REAL NOT NULL DEFAULT 0 CHECK (amount >= 0),
            status TEXT NOT NULL DEFAULT 'recorded'
                CHECK (status IN ('recorded', 'checked')),
            created_by TEXT NOT NULL DEFAULT '',
            checked_by TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            checked_at TEXT,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        )
    """)
    _ensure_column(conn, "product_returns", "location_id", "INTEGER NOT NULL DEFAULT 1")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_product_returns_order_product
        ON product_returns(order_id, product_pk, product_generation)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS operating_expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spent_on TEXT NOT NULL,
            category TEXT NOT NULL,
            amount REAL NOT NULL CHECK (amount > 0),
            payment_method TEXT NOT NULL DEFAULT 'cash',
            note TEXT NOT NULL DEFAULT '',
            denomination_json TEXT,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    expense_columns = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(operating_expenses)"
        ).fetchall()
    }
    if "payment_method" not in expense_columns:
        conn.execute(
            "ALTER TABLE operating_expenses "
            "ADD COLUMN payment_method TEXT NOT NULL DEFAULT 'cash'"
        )
    if "denomination_json" not in expense_columns:
        conn.execute(
            "ALTER TABLE operating_expenses ADD COLUMN denomination_json TEXT"
        )
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_operating_expenses_date
        ON operating_expenses(spent_on, id DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS finance_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL,
            details TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS team_announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS team_announcement_reads (
            staff_user_id INTEGER NOT NULL,
            announcement_id INTEGER NOT NULL,
            read_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (staff_user_id, announcement_id),
            FOREIGN KEY (staff_user_id) REFERENCES staff_users(id) ON DELETE CASCADE,
            FOREIGN KEY (announcement_id) REFERENCES team_announcements(id)
                ON DELETE CASCADE
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_team_announcements_pinned
        ON team_announcements(pinned DESC, id DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_group_members (
            group_id INTEGER NOT NULL,
            rep_id INTEGER NOT NULL,
            added_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (group_id, rep_id),
            FOREIGN KEY (group_id) REFERENCES chat_groups(id),
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            rep_id INTEGER,
            client_message_id TEXT,
            sender_name TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (group_id) REFERENCES chat_groups(id),
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id)
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_messages_mobile_id
        ON chat_messages(rep_id, client_message_id)
        WHERE rep_id IS NOT NULL AND client_message_id IS NOT NULL
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_chat_messages_group_id
        ON chat_messages(group_id, id DESC)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rep_attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_id INTEGER NOT NULL,
            work_date TEXT NOT NULL,
            checked_in_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            is_late INTEGER NOT NULL DEFAULT 0,
            minutes_late INTEGER NOT NULL DEFAULT 0,
            UNIQUE (rep_id, work_date),
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id)
        )
    """)
    _ensure_column(
        conn, "rep_attendance", "is_late", "INTEGER NOT NULL DEFAULT 0"
    )
    _ensure_column(
        conn, "rep_attendance", "minutes_late", "INTEGER NOT NULL DEFAULT 0"
    )
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_rep_attendance_date
        ON rep_attendance(work_date, rep_id)
    """)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS rep_attendance_holidays (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            work_date TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS rep_attendance_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rep_id INTEGER NOT NULL,
            work_date TEXT NOT NULL,
            note TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (rep_id) REFERENCES sales_reps(id)
        );
        CREATE INDEX IF NOT EXISTS idx_rep_attendance_notes_date_rep
            ON rep_attendance_notes(work_date, rep_id, id);
    """)

    if imported_database:
        _migrate_imported_database_data(conn)

    conn.commit()
    conn.close()

    if product_count() == 0 and os.path.exists(EXCEL_FILE):
        # log_activity=False: this is the one-time bootstrap import on a
        # brand new database, not a real "someone just uploaded this"
        # event. Without this, a fresh install would flood the
        # notification bell with 200+ "product added" entries on day one
        # instead of starting with a clean feed.
        import_excel_into_db(EXCEL_FILE, replace=True, log_activity=False)


STAFF_PERMISSION_KEYS = (
    "admin.access",
    "dashboard.view",
    "catalog.view",
    "products.manage",
    "orders.manage",
    "deliveries.manage",
    "returns.manage",
    "outlets.manage",
    "sales_report.view",
    "finance.manage",
    "communications.manage",
    "attendance.view",
    "backup.manage",
    "inventory.manage",
    "stock_counts.manage",
    "purchases.manage",
    "settlements.manage",
    "catalog_import.manage",
    "user_management.manage",
    "role_management.manage",
    "team.manage",
    "leader_prices.view",
    "leader_prices.toggle",
    "areas.manage",
    "business.manage",
)


def get_staff_user_by_username(username):
    username = str(username or "").strip()
    if not username:
        return None
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT u.*, r.name AS role_name, r.label AS role_label
            FROM staff_users u
            JOIN roles r ON r.id = u.role_id
            WHERE u.username = ? AND u.active = 1
            """,
            (username,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_staff_user(staff_user_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT u.*, r.name AS role_name, r.label AS role_label
            FROM staff_users u
            JOIN roles r ON r.id = u.role_id
            WHERE u.id = ?
            """,
            (staff_user_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def create_staff_session(
    token_hash,
    staff_user_id,
    username,
    display_name,
    device_name,
    user_agent,
    expires_at,
):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO staff_sessions
                (token_hash, staff_user_id, username, display_name, device_name,
                 user_agent, created_at, last_seen_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(token_hash),
                staff_user_id,
                str(username or "")[:120],
                str(display_name or "")[:120],
                str(device_name or "")[:40],
                str(user_agent or "")[:500],
                now,
                now,
                float(expires_at),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def touch_staff_session(token_hash, staff_user_id, username, expires_at):
    now = datetime.now(timezone.utc)
    touch_cutoff = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    conn = get_db_connection()
    try:
        if staff_user_id is None:
            row = conn.execute(
                """
                SELECT id, last_seen_at FROM staff_sessions
                WHERE token_hash = ? AND staff_user_id IS NULL
                  AND revoked_at IS NULL AND expires_at > ?
                """,
                (str(token_hash), time.time()),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id, last_seen_at FROM staff_sessions
                WHERE token_hash = ? AND staff_user_id = ?
                  AND revoked_at IS NULL AND expires_at > ?
                """,
                (str(token_hash), int(staff_user_id), time.time()),
            ).fetchone()
        if row is None:
            return False
        if row["last_seen_at"] is None or row["last_seen_at"] < touch_cutoff:
            conn.execute(
                """
                UPDATE staff_sessions
                SET last_seen_at = ?, expires_at = ?
                WHERE id = ?
                """,
                (now.isoformat(timespec="seconds"), float(expires_at), row["id"]),
            )
            conn.commit()
        return True
    finally:
        conn.close()


def get_active_staff_sessions():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT s.id AS session_id, s.username,
                   COALESCE(u.display_name, s.display_name) AS display_name,
                   s.device_name, s.user_agent, s.created_at, s.last_seen_at,
                   s.expires_at
            FROM staff_sessions s
            LEFT JOIN staff_users u ON u.id = s.staff_user_id
            WHERE s.revoked_at IS NULL AND s.expires_at > ?
              AND (s.staff_user_id IS NULL OR u.active = 1)
            ORDER BY s.last_seen_at DESC, s.id DESC
            """,
            (time.time(),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def rename_staff_session(session_id, device_name):
    device_name = str(device_name or "").strip()
    if not device_name or len(device_name) > 40:
        raise ValueError("Device name is required and must be 40 characters or fewer.")
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE staff_sessions SET device_name = ?
        WHERE id = ? AND revoked_at IS NULL AND expires_at > ?
        """,
        (device_name, session_id, time.time()),
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def revoke_staff_session(session_id):
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE staff_sessions SET revoked_at = ?
        WHERE id = ? AND revoked_at IS NULL
        """,
        (datetime.now(timezone.utc).isoformat(timespec="seconds"), session_id),
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def revoke_staff_session_token(token_hash):
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE staff_sessions SET revoked_at = ?
        WHERE token_hash = ? AND revoked_at IS NULL
        """,
        (
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            str(token_hash),
        ),
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def get_staff_user_permissions(staff_user_id):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT rp.perm_key
            FROM staff_users u
            JOIN role_permissions rp ON rp.role_id = u.role_id
            WHERE u.id = ? AND u.active = 1
            """,
            (staff_user_id,),
        ).fetchall()
        return {row["perm_key"] for row in rows}
    finally:
        conn.close()


def get_staff_notification_unread_count(staff_key):
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT last_order_edit_id FROM staff_notification_state WHERE staff_key = ?",
            (staff_key,),
        ).fetchone()
        last_seen_id = row["last_order_edit_id"] if row else 0
        return conn.execute(
            "SELECT COUNT(*) AS count FROM order_edit_log WHERE id > ?",
            (last_seen_id,),
        ).fetchone()["count"]
    finally:
        conn.close()


def mark_staff_order_edits_seen(staff_key, last_edit_id):
    staff_key = str(staff_key or "").strip()
    if not staff_key or len(staff_key) > 120:
        raise ValueError("A valid staff notification key is required.")
    last_edit_id = int(last_edit_id or 0)
    if last_edit_id < 0:
        raise ValueError("Notification history ID cannot be negative.")
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO staff_notification_state (
                staff_key, last_order_edit_id
            ) VALUES (?, ?)
            ON CONFLICT(staff_key) DO UPDATE SET
                last_order_edit_id = MAX(
                    staff_notification_state.last_order_edit_id,
                    excluded.last_order_edit_id
                ),
                updated_at = CURRENT_TIMESTAMP
            """,
            (staff_key, last_edit_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_staff_users():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT u.id, u.username, u.display_name, u.role_id, u.active,
                   u.team, u.department_id, d.name AS department_name,
                   u.created_by, u.created_at, u.updated_at,
                   r.name AS role_name, r.label AS role_label
            FROM staff_users u
            JOIN roles r ON r.id = u.role_id
            LEFT JOIN departments d ON d.id = u.department_id
            ORDER BY u.active DESC, u.display_name COLLATE NOCASE, u.username
            """
        ).fetchall()
        users = [dict(row) for row in rows]
        location_rows = conn.execute(
            """
            SELECT staff_user_id, location_id, is_home
            FROM staff_user_stock_locations
            ORDER BY location_id
            """
        ).fetchall()
        locations_by_user = {}
        home_by_user = {}
        for row in location_rows:
            locations_by_user.setdefault(row["staff_user_id"], []).append(
                row["location_id"]
            )
            if row["is_home"]:
                home_by_user[row["staff_user_id"]] = row["location_id"]
        for user in users:
            user["stock_location_ids"] = locations_by_user.get(user["id"], [])
            user["home_stock_location_id"] = home_by_user.get(user["id"])
        return users
    finally:
        conn.close()


def get_staff_user_stock_location_ids(staff_user_id):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT location_id FROM staff_user_stock_locations
            WHERE staff_user_id = ? ORDER BY location_id
            """,
            (int(staff_user_id),),
        ).fetchall()
        return [row["location_id"] for row in rows]
    finally:
        conn.close()


def get_staff_user_accessible_stock_location_ids(staff_user_id):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            WITH RECURSIVE accessible(location_id) AS (
                SELECT assignments.location_id
                FROM staff_user_stock_locations assignments
                JOIN stock_locations locations ON locations.id = assignments.location_id
                WHERE assignments.staff_user_id = ? AND locations.active = 1
                UNION
                SELECT locations.id
                FROM stock_locations AS locations
                JOIN accessible ON locations.parent_location_id = accessible.location_id
                WHERE locations.active = 1
            )
            SELECT location_id FROM accessible ORDER BY location_id
            """,
            (int(staff_user_id),),
        ).fetchall()
        return [row["location_id"] for row in rows]
    finally:
        conn.close()


def get_staff_user_home_stock_location_id(staff_user_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT assignments.location_id
            FROM staff_user_stock_locations assignments
            JOIN stock_locations locations ON locations.id = assignments.location_id
            WHERE assignments.staff_user_id = ?
              AND assignments.is_home = 1
              AND locations.active = 1
            """,
            (int(staff_user_id),),
        ).fetchone()
        return row["location_id"] if row else None
    finally:
        conn.close()


def set_staff_user_stock_locations(staff_user_id, location_ids):
    try:
        staff_user_id = int(staff_user_id)
        location_ids = sorted({int(location_id) for location_id in location_ids})
    except (TypeError, ValueError):
        raise ValueError("Choose valid stock locations.") from None
    if staff_user_id <= 0 or any(location_id <= 0 for location_id in location_ids):
        raise ValueError("Choose valid stock locations.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM staff_users WHERE id = ?", (staff_user_id,)
        ).fetchone() is None:
            raise ValueError("Staff account not found.")
        if location_ids:
            placeholders = ",".join("?" for _ in location_ids)
            found = conn.execute(
                f"""
                SELECT id FROM stock_locations
                WHERE id IN ({placeholders}) AND active = 1
                """,
                location_ids,
            ).fetchall()
            if {row["id"] for row in found} != set(location_ids):
                raise ValueError("Choose valid stock locations.")
        current_home = conn.execute(
            """
            SELECT location_id FROM staff_user_stock_locations
            WHERE staff_user_id = ? AND is_home = 1
            """,
            (staff_user_id,),
        ).fetchone()
        home_location_id = (
            current_home["location_id"]
            if current_home and current_home["location_id"] in location_ids
            else None
        )
        if home_location_id is None and location_ids:
            default_location = conn.execute(
                """
                SELECT id FROM stock_locations
                WHERE is_default = 1 AND active = 1
                ORDER BY id LIMIT 1
                """
            ).fetchone()
            home_location_id = (
                default_location["id"]
                if default_location and default_location["id"] in location_ids
                else location_ids[0]
            )
        conn.execute(
            "DELETE FROM staff_user_stock_locations WHERE staff_user_id = ?",
            (staff_user_id,),
        )
        conn.executemany(
            """
            INSERT INTO staff_user_stock_locations
                (staff_user_id, location_id, is_home)
            VALUES (?, ?, ?)
            """,
            [
                (staff_user_id, location_id, location_id == home_location_id)
                for location_id in location_ids
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_staff_user_home_stock_location(staff_user_id, location_id):
    try:
        staff_user_id = int(staff_user_id)
        location_id = int(location_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid home stock location.") from None
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            """
            SELECT 1 FROM staff_user_stock_locations assignments
            JOIN stock_locations locations ON locations.id = assignments.location_id
            WHERE assignments.staff_user_id = ?
              AND assignments.location_id = ?
              AND locations.active = 1
            """,
            (staff_user_id, location_id),
        ).fetchone() is None:
            raise ValueError("Home location must be assigned to this staff account.")
        conn.execute(
            "UPDATE staff_user_stock_locations SET is_home = 0 WHERE staff_user_id = ?",
            (staff_user_id,),
        )
        conn.execute(
            """
            UPDATE staff_user_stock_locations SET is_home = 1
            WHERE staff_user_id = ? AND location_id = ?
            """,
            (staff_user_id, location_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_staff_roles():
    conn = get_db_connection()
    try:
        roles = conn.execute(
            """
            SELECT r.*,
                   (SELECT COUNT(*) FROM staff_users u WHERE u.role_id = r.id) AS user_count
            FROM roles r
            ORDER BY r.is_system DESC, r.label COLLATE NOCASE
            """
        ).fetchall()
        result = []
        for role in roles:
            data = dict(role)
            data["permissions"] = {
                row["perm_key"]
                for row in conn.execute(
                    "SELECT perm_key FROM role_permissions WHERE role_id = ?",
                    (role["id"],),
                ).fetchall()
            }
            result.append(data)
        return result
    finally:
        conn.close()


def create_staff_user(
    username, display_name, password_hash, role_id, *, actor="",
    team="", department_id=None
):
    username = str(username or "").strip()
    display_name = str(display_name or "").strip()
    password_hash = str(password_hash or "").strip()
    actor = str(actor or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", username):
        raise ValueError("Username must be 3-64 letters, numbers, dots, dashes, or underscores.")
    if not display_name or len(display_name) > 120:
        raise ValueError("Display name is required and must be 120 characters or fewer.")
    if not password_hash or len(password_hash) > 512:
        raise ValueError("A valid password is required.")
    if len(actor) > 120:
        raise ValueError("Creator name is too long.")
    team = str(team or "").strip()
    if len(team) > 80:
        raise ValueError("Team must be 80 characters or fewer.")
    if department_id in ("", None):
        department_id = None
    else:
        try:
            department_id = int(department_id)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid department.") from None
    try:
        role_id = int(role_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid role.") from None

    conn = get_db_connection()
    try:
        role = conn.execute(
            "SELECT id, name FROM roles WHERE id = ?", (role_id,)
        ).fetchone()
        if role is None:
            raise ValueError("Choose a valid role.")
        if department_id is not None and conn.execute(
            "SELECT 1 FROM departments WHERE id = ?", (department_id,)
        ).fetchone() is None:
            raise ValueError("Choose a valid department.")
        if conn.execute(
            "SELECT 1 FROM staff_users WHERE username = ? COLLATE NOCASE",
            (username,),
        ).fetchone():
            raise ValueError("That username is already in use.")
        cursor = conn.execute(
            """
            INSERT INTO staff_users
                (username, display_name, password_hash, role_id, created_by,
                 team, department_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                username, display_name, password_hash, role_id, actor,
                team, department_id,
            ),
        )
        if role["name"] not in {"owner", "finance"}:
            main_location = conn.execute(
                "SELECT id FROM stock_locations WHERE is_default = 1 ORDER BY id LIMIT 1"
            ).fetchone()
            if main_location:
                conn.execute(
                    """
                    INSERT INTO staff_user_stock_locations
                        (staff_user_id, location_id, is_home)
                    VALUES (?, ?, 1)
                    """,
                    (cursor.lastrowid, main_location["id"]),
                )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_first_owner(username, display_name, password_hash):
    username = str(username or "").strip()
    display_name = str(display_name or "").strip()
    password_hash = str(password_hash or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", username):
        raise ValueError("Username must be 3-64 letters, numbers, dots, dashes, or underscores.")
    if not display_name or len(display_name) > 120:
        raise ValueError("Name is required and must be 120 characters or fewer.")
    if not password_hash or len(password_hash) > 512:
        raise ValueError("A valid password is required.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM staff_users LIMIT 1").fetchone():
            raise ValueError("Initial owner setup has already been completed.")
        role = conn.execute(
            "SELECT id FROM roles WHERE name = 'owner'"
        ).fetchone()
        if role is None:
            raise ValueError("The owner role is not available.")
        cursor = conn.execute(
            """
            INSERT INTO staff_users
                (username, display_name, password_hash, role_id, created_by)
            VALUES (?, ?, ?, ?, 'First-run setup')
            """,
            (username, display_name, password_hash, role["id"]),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_staff_user(
    staff_user_id,
    display_name,
    role_id,
    active,
    *,
    password_hash=None,
    team=None,
    department_id=None,
):
    department_provided = department_id is not None
    display_name = str(display_name or "").strip()
    if not display_name or len(display_name) > 120:
        raise ValueError("Display name is required and must be 120 characters or fewer.")
    try:
        role_id = int(role_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid role.") from None
    if isinstance(active, bool):
        active_value = int(active)
    elif str(active).strip().lower() in {"1", "true", "yes", "on"}:
        active_value = 1
    elif str(active).strip().lower() in {"0", "false", "no", "off"}:
        active_value = 0
    else:
        raise ValueError("Choose a valid account status.")
    if password_hash is not None:
        password_hash = str(password_hash).strip()
        if not password_hash or len(password_hash) > 512:
            raise ValueError("A valid password is required.")
    if team is not None:
        team = str(team or "").strip()
        if len(team) > 80:
            raise ValueError("Team must be 80 characters or fewer.")
    if department_id is not None:
        if department_id == "":
            department_id = None
        else:
            try:
                department_id = int(department_id)
            except (TypeError, ValueError):
                raise ValueError("Choose a valid department.") from None

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM roles WHERE id = ?", (role_id,)
        ).fetchone() is None:
            raise ValueError("Choose a valid role.")
        if department_id is not None and conn.execute(
            "SELECT 1 FROM departments WHERE id = ?", (department_id,)
        ).fetchone() is None:
            raise ValueError("Choose a valid department.")
        if conn.execute(
            "SELECT 1 FROM staff_users WHERE id = ?", (staff_user_id,)
        ).fetchone() is None:
            raise ValueError("Staff account not found.")
        assignments = [
            "display_name = ?", "role_id = ?", "active = ?",
            "updated_at = CURRENT_TIMESTAMP",
        ]
        values = [display_name, role_id, active_value]
        if team is not None:
            assignments.append("team = ?")
            values.append(team)
        if department_provided:
            assignments.append("department_id = ?")
            values.append(department_id)
        if password_hash is None:
            conn.execute(
                f"UPDATE staff_users SET {', '.join(assignments)} WHERE id = ?",
                (*values, staff_user_id),
            )
        else:
            assignments.append("password_hash = ?")
            values.append(password_hash)
            conn.execute(
                f"UPDATE staff_users SET {', '.join(assignments)} WHERE id = ?",
                (*values, staff_user_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_departments():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT d.id, d.name, d.created_by, d.created_at,
                   COUNT(u.id) AS member_count
            FROM departments d
            LEFT JOIN staff_users u ON u.department_id = d.id
            GROUP BY d.id
            ORDER BY d.name COLLATE NOCASE
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def create_department(name, *, actor=""):
    name = str(name or "").strip()
    actor = str(actor or "").strip()
    if not name or len(name) > 80:
        raise ValueError("Department name is required and must be 80 characters or fewer.")
    if len(actor) > 120:
        raise ValueError("Creator name is too long.")
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "INSERT INTO departments (name, created_by) VALUES (?, ?)",
            (name, actor),
        )
        conn.commit()
        return cursor.lastrowid
    except sqlite3.IntegrityError:
        conn.rollback()
        raise ValueError("That department already exists.") from None
    finally:
        conn.close()


def delete_department(department_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute(
            "SELECT 1 FROM departments WHERE id = ?", (department_id,)
        ).fetchone()
        if exists is None:
            raise ValueError("Department not found.")
        conn.execute(
            "UPDATE staff_users SET department_id = NULL WHERE department_id = ?",
            (department_id,),
        )
        conn.execute("DELETE FROM departments WHERE id = ?", (department_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _validate_staff_permissions(permissions):
    if not isinstance(permissions, (list, tuple, set)):
        raise ValueError("Choose valid permissions.")
    values = set(permissions)
    if values - set(STAFF_PERMISSION_KEYS):
        raise ValueError("Choose valid permissions.")
    return values


def create_staff_role(name, label, permissions):
    name = str(name or "").strip().lower()
    label = str(label or "").strip()
    permissions = _validate_staff_permissions(permissions)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", name):
        raise ValueError("Role ID must be 2-40 lowercase letters, numbers, dashes, or underscores.")
    if not label or len(label) > 80:
        raise ValueError("Role name is required and must be 80 characters or fewer.")
    conn = get_db_connection()
    try:
        if conn.execute(
            "SELECT 1 FROM roles WHERE name = ?", (name,)
        ).fetchone():
            raise ValueError("That role ID is already in use.")
        cursor = conn.execute(
            "INSERT INTO roles (name, label) VALUES (?, ?)",
            (name, label),
        )
        role_id = cursor.lastrowid
        conn.executemany(
            "INSERT INTO role_permissions (role_id, perm_key) VALUES (?, ?)",
            [(role_id, permission) for permission in sorted(permissions)],
        )
        conn.commit()
        return role_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_staff_role(role_id, label, permissions):
    label = str(label or "").strip()
    permissions = _validate_staff_permissions(permissions)
    if not label or len(label) > 80:
        raise ValueError("Role name is required and must be 80 characters or fewer.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        role = conn.execute(
            "SELECT id, name FROM roles WHERE id = ?", (role_id,)
        ).fetchone()
        if role is None:
            raise ValueError("Role not found.")
        if role["name"] == "owner":
            permissions = set(STAFF_PERMISSION_KEYS)
        conn.execute(
            "UPDATE roles SET label = ? WHERE id = ?", (label, role_id)
        )
        conn.execute(
            "DELETE FROM role_permissions WHERE role_id = ?", (role_id,)
        )
        conn.executemany(
            "INSERT INTO role_permissions (role_id, perm_key) VALUES (?, ?)",
            [(role_id, permission) for permission in sorted(permissions)],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_staff_role(role_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        role = conn.execute(
            "SELECT is_system FROM roles WHERE id = ?", (role_id,)
        ).fetchone()
        if role is None:
            raise ValueError("Role not found.")
        if role["is_system"]:
            raise ValueError("Built-in roles cannot be deleted.")
        if conn.execute(
            "SELECT 1 FROM staff_users WHERE role_id = ? LIMIT 1", (role_id,)
        ).fetchone():
            raise ValueError("A role assigned to staff accounts cannot be deleted.")
        conn.execute("DELETE FROM roles WHERE id = ?", (role_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ------------------------
# Row <-> dict mapping
# ------------------------

def _row_to_dict(row):
    return {
        "id": row["id"],
        "Product ID": row["product_id"],
        "Product Name": row["product_name"],
        "UPC": row["upc"],
        "Unit": row["unit"],
        "Retail": row["retail"],
        "Wholesale": row["wholesale"],
        "Category": row["category"],
        "Status": row["status"],
        "Description": row["description"] if "description" in row.keys() else "",
        "Supplier": row["supplier"] if "supplier" in row.keys() else "",
        "has_image": bool(row["has_image"]) if "has_image" in row.keys() else False,
        "last_price_change": row["last_price_change"] if "last_price_change" in row.keys() else None,
        "last_price_direction": row["last_price_direction"] if "last_price_direction" in row.keys() else None,
    }


def _log_activity(conn, event_type, product_id, product_name, details, generation=1, source="manual"):
    """Insert an activity_log row - the single source the notification
    bell reads from. Caller is responsible for commit/close (shares a
    transaction with whatever write triggered it)."""

    conn.execute(
        """
        INSERT INTO activity_log (event_type, product_id, generation, product_name, details, source)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (event_type, product_id, generation, product_name, details, source),
    )


def _format_price_change_details(old_retail, new_retail, old_wholesale, new_wholesale):
    """Build a short human-readable summary for the public activity feed.

    The notification bell only reports retail/wholesale changes because
    those are the customer-facing values and the public /api/activity
    endpoint is unauthenticated.
    """

    parts = []
    if old_retail != new_retail:
        parts.append(f"Retail: {old_retail:,.0f} \u2192 {new_retail:,.0f} Ks")
    if old_wholesale != new_wholesale:
        parts.append(f"Wholesale: {old_wholesale:,.0f} \u2192 {new_wholesale:,.0f} Ks")
    return " \u2022 ".join(parts)


def _format_activity_message(event_type, product_name, **kwargs):
    """Format human-readable activity messages for the notification bell.
    
    Returns a dict with 'title' and 'message' for consistent formatting.
    """
    name = product_name or "a product"
    
    if event_type == "product_added":
        source = kwargs.get("source", "manual")
        if source == "excel_upload":
            return {
                "title": f"Added: {name}",
                "message": "Added via catalog upload"
            }
        return {
            "title": f"Added: {name}",
            "message": "New product added"
        }
    
    elif event_type == "product_replaced":
        old_name = kwargs.get("old_name", "previous product")
        return {
            "title": f"Replaced: {name}",
            "message": f"Replaced \"{old_name}\""
        }
    
    elif event_type == "price_changed":
        retail_change = kwargs.get("retail_change")
        wholesale_change = kwargs.get("wholesale_change")
        parts = []
        if retail_change:
            direction = "increased" if retail_change > 0 else "decreased"
            parts.append(f"Retail {direction} to {kwargs.get('new_retail', 0):,.0f} Ks")
        if wholesale_change:
            direction = "increased" if wholesale_change > 0 else "decreased"
            parts.append(f"Wholesale {direction} to {kwargs.get('new_wholesale', 0):,.0f} Ks")
        return {
            "title": f"Price updated: {name}",
            "message": " \u2022 ".join(parts) if parts else "Price updated"
        }
    
    elif event_type == "out_of_stock":
        return {
            "title": f"Out of stock: {name}",
            "message": "Marked as Out of Stock"
        }
    
    elif event_type == "back_in_stock":
        return {
            "title": f"Back in stock: {name}",
            "message": "Now available (In Stock)"
        }
    
    return {
        "title": f"Update: {name}",
        "message": "Catalog updated"
    }


def _log_price_change(conn, product_id, product_name, old_retail, new_retail,
                       old_wholesale, new_wholesale, source, generation=1,
                       old_base_price=None, new_base_price=None,
                       old_actual_base=None, new_actual_base=None,
                       old_b2c=None, new_b2c=None):
    """Insert a price_history row only when a real price change occurred.

    All price tiers are stored for the admin history. Only Retail and
    Wholesale changes are emitted to the public activity feed.
    """

    if (
        old_retail == new_retail
        and old_wholesale == new_wholesale
        and old_base_price == new_base_price
        and old_actual_base == new_actual_base
        and old_b2c == new_b2c
    ):
        return

    conn.execute(
        """
        INSERT INTO price_history
            (product_id, generation, product_name, old_retail, new_retail,
             old_wholesale, new_wholesale, source, old_base_price,
             new_base_price, old_actual_base, new_actual_base, old_b2c, new_b2c)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            product_id,
            generation,
            product_name,
            old_retail,
            new_retail,
            old_wholesale,
            new_wholesale,
            source,
            old_base_price,
            new_base_price,
            old_actual_base,
            new_actual_base,
            old_b2c,
            new_b2c,
        ),
    )

    if old_retail != new_retail or old_wholesale != new_wholesale:
        _log_activity(
            conn,
            event_type="price_changed",
            product_id=product_id,
            generation=generation,
            product_name=product_name,
            details=_format_price_change_details(old_retail, new_retail, old_wholesale, new_wholesale),
        )


def add_push_subscription(
    endpoint,
    p256dh,
    auth,
    *,
    user_key="",
    user_label="",
    device_name="",
    user_agent="",
):
    """Stores (or refreshes) one device's push subscription. Upserted on
    endpoint since that's the actual unique identity of a subscription -
    a browser re-subscribing with the same endpoint but rotated keys
    should overwrite, not duplicate."""
    conn = get_db_connection()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO push_subscriptions
            (endpoint, p256dh, auth, user_key, user_label, device_name,
             user_agent, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(endpoint) DO UPDATE SET
            p256dh = excluded.p256dh,
            auth = excluded.auth,
            user_key = excluded.user_key,
            user_label = excluded.user_label,
            device_name = excluded.device_name,
            user_agent = excluded.user_agent,
            last_seen_at = excluded.last_seen_at
        """,
        (
            endpoint,
            p256dh,
            auth,
            str(user_key or "")[:160],
            str(user_label or "")[:120],
            str(device_name or "")[:40],
            str(user_agent or "")[:500],
            now,
        ),
    )
    conn.commit()
    conn.close()


def remove_push_subscription(endpoint, *, user_key=None):
    """Called both when a device explicitly unsubscribes and when
    push.py discovers a dead endpoint (browser returned 404/410)."""
    conn = get_db_connection()
    if user_key is None:
        conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))
    else:
        conn.execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ? AND user_key = ?",
            (endpoint, str(user_key)[:160]),
        )
    conn.commit()
    conn.close()


def get_all_push_subscriptions():
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM push_subscriptions").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def log_push_delivery(
    subscription_id,
    user_label,
    device_name,
    title,
    body,
    url,
    *,
    sent,
):
    conn = get_db_connection()
    conn.execute(
        """
        INSERT INTO push_delivery_history
            (subscription_id, user_label, device_name, title, body, url, outcome)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            subscription_id,
            str(user_label or "")[:120],
            str(device_name or "")[:40],
            str(title or "")[:200],
            str(body or "")[:1000],
            str(url or "")[:500],
            "sent" if sent else "failed",
        ),
    )
    conn.commit()
    conn.close()


def get_push_monitor_data(limit=100):
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 100
    conn = get_db_connection()
    try:
        subscriptions = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, user_label, device_name, user_agent, created_at,
                       last_seen_at
                FROM push_subscriptions
                ORDER BY last_seen_at DESC, id DESC
                """
            ).fetchall()
        ]
        history = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, subscription_id, user_label, device_name, title,
                       body, url, outcome, created_at
                FROM push_delivery_history
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        ]
        return {"subscriptions": subscriptions, "history": history}
    finally:
        conn.close()


def rename_push_subscription(subscription_id, device_name):
    device_name = str(device_name or "").strip()
    if not device_name or len(device_name) > 40:
        raise ValueError("Device name is required and must be 40 characters or fewer.")
    conn = get_db_connection()
    cursor = conn.execute(
        "UPDATE push_subscriptions SET device_name = ? WHERE id = ?",
        (device_name, subscription_id),
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def _log_status_change(conn, product_id, product_name, old_status, new_status, generation=1):
    """Logs an activity_log entry when a product's Status actually changes
    (e.g. 'In Stock' -> 'Out Of Stock'). Same "only if it actually
    changed" guard as _log_price_change, and shares its transaction with
    the caller for the same reason (commit/close is the caller's job).

    Two distinct event_types instead of one generic "status_changed" -
    same reasoning as product_added vs price_changed being separate: it
    lets the bell/activity feed show a different icon/color for
    "went out of stock" vs "back in stock" without the client having to
    parse the details string to figure out which happened."""

    old_status = (old_status or "").strip()
    new_status = (new_status or "").strip()

    if not new_status or old_status == new_status:
        return

    event_type = "back_in_stock" if new_status == "In Stock" else "out_of_stock"

    _log_activity(
        conn,
        event_type=event_type,
        product_id=product_id,
        generation=generation,
        product_name=product_name,
        details=f"{old_status or 'Unknown'} \u2192 {new_status}",
    )


# ------------------------
# Reads
# ------------------------

def product_count():
    conn = get_db_connection()
    count = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
    conn.close()
    return count


def get_all_products(include_internal=False, catalog_only=False):
    conn = get_db_connection()
    where_clause = (
        "WHERE COALESCE(p.sellable, 1) = 1 "
        "AND (p.supplier IS NULL OR TRIM(p.supplier) = '' "
        "OR p.supplier NOT IN (SELECT supplier FROM supplier_state WHERE closed = 1))"
        if catalog_only
        else ""
    )
    rows = conn.execute("""
        SELECT p.*,
               (SELECT changed_at FROM price_history
                WHERE product_id = p.product_id
                ORDER BY changed_at DESC, id DESC LIMIT 1) as last_price_change,
               (SELECT CASE
                    WHEN COALESCE(new_retail, 0) > COALESCE(old_retail, 0) THEN 'up'
                    WHEN COALESCE(new_retail, 0) < COALESCE(old_retail, 0) THEN 'down'
                    WHEN COALESCE(new_wholesale, 0) > COALESCE(old_wholesale, 0) THEN 'up'
                    WHEN COALESCE(new_wholesale, 0) < COALESCE(old_wholesale, 0) THEN 'down'
                    ELSE 'none'
                END
                FROM price_history
                WHERE product_id = p.product_id
                ORDER BY changed_at DESC, id DESC LIMIT 1) as last_price_direction
        FROM products p
        {where_clause}
        ORDER BY p.id ASC
    """.format(where_clause=where_clause)).fetchall()
    conn.close()
    products = [_row_to_dict(r) for r in rows]
    if include_internal:
        for product, row in zip(products, rows):
            product.update(_admin_product_values(row))
    return products


def add_market_price_note(
    product_pk, market, kind, price, observed_on, source="", note="", *, actor=""
):
    try:
        product_pk = int(product_pk)
        price = _validated_stock_number(
            price, field_name="Market price", allow_zero=False
        )
        observed_on = date.fromisoformat(str(observed_on))
    except (TypeError, ValueError):
        raise ValueError("Choose a product, positive price, and valid observation date.") from None
    kind = str(kind or "").strip().lower()
    if kind not in {"buy", "sell"}:
        raise ValueError("Choose whether the market price is a buy or sell price.")
    market = str(market or "").strip()
    source = str(source or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    if len(market) > 160 or len(source) > 160 or len(note) > 1000 or len(actor) > 120:
        raise ValueError("Market price details exceed the allowed length.")
    conn = get_db_connection()
    try:
        if not conn.execute(
            "SELECT 1 FROM products WHERE id = ?", (product_pk,)
        ).fetchone():
            raise ValueError("Selected product was not found.")
        cursor = conn.execute(
            """
            INSERT INTO market_price_notes
                (product_pk, market, kind, price, observed_on, source, note, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                product_pk,
                market,
                kind,
                price,
                observed_on.isoformat(),
                source,
                note,
                actor,
            ),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_market_price_notes(limit=100):
    limit = max(1, min(int(limit), 500))
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT n.*, p.product_id, p.product_name, p.unit
            FROM market_price_notes n
            JOIN products p ON p.id = n.product_pk
            ORDER BY n.observed_on DESC, n.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_latest_product_market_prices(product_pk):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT kind, price, observed_on, market, source
            FROM market_price_notes
            WHERE product_pk = ?
            ORDER BY observed_on DESC, id DESC
            """,
            (int(product_pk),),
        ).fetchall()
        latest = {}
        for row in rows:
            if row["kind"] not in latest:
                latest[row["kind"]] = dict(row)
        return latest
    finally:
        conn.close()


def get_cheapest_supplier_history(product_pk, limit=10):
    limit = max(1, min(int(limit), 50))
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT po.supplier, MIN(poi.unit_cost) AS lowest_unit_cost,
                   MAX(po.order_date) AS latest_order_date,
                   COUNT(DISTINCT po.id) AS purchase_count
            FROM purchase_order_items poi
            JOIN purchase_orders po ON po.id = poi.purchase_order_id
            JOIN products product
              ON product.id = poi.product_pk
             AND product.generation = poi.generation
            WHERE poi.product_pk = ?
              AND po.status != 'cancelled'
            GROUP BY po.supplier
            ORDER BY lowest_unit_cost, po.supplier COLLATE NOCASE
            LIMIT ?
            """,
            (int(product_pk), limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def delete_market_price_note(note_id):
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM market_price_notes WHERE id = ?", (int(note_id),)
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def get_categories(catalog_only=False):
    conn = get_db_connection()
    catalog_clause = (
        " AND COALESCE(sellable, 1) = 1 "
        "AND (supplier IS NULL OR TRIM(supplier) = '' "
        "OR supplier NOT IN (SELECT supplier FROM supplier_state WHERE closed = 1))"
        if catalog_only
        else ""
    )
    rows = conn.execute(
        "SELECT DISTINCT category FROM products WHERE category IS NOT NULL AND category != ''"
        f"{catalog_clause} ORDER BY category ASC"
    ).fetchall()
    conn.close()
    return [r["category"] for r in rows]


def get_supplier_states():
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT p.supplier AS name,
               COUNT(*) AS product_count,
               COALESCE(s.closed, 0) AS closed
        FROM products p
        LEFT JOIN supplier_state s ON s.supplier = p.supplier
        WHERE p.supplier IS NOT NULL AND TRIM(p.supplier) != ''
        GROUP BY p.supplier
        ORDER BY p.supplier COLLATE NOCASE
    """).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def set_supplier_closed(supplier, closed):
    supplier = (supplier or "").strip()
    if not supplier:
        return False
    conn = get_db_connection()
    exists = conn.execute(
        "SELECT 1 FROM products WHERE supplier = ? LIMIT 1", (supplier,)
    ).fetchone()
    if not exists:
        conn.close()
        return False
    conn.execute(
        """
        INSERT INTO supplier_state (supplier, closed, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(supplier) DO UPDATE SET
            closed = excluded.closed,
            updated_at = CURRENT_TIMESTAMP
        """,
        (supplier, 1 if closed else 0),
    )
    conn.commit()
    conn.close()
    return True


def get_product(product_pk, include_internal=False):
    conn = get_db_connection()
    row = conn.execute("""
        SELECT p.*,
               (SELECT changed_at FROM price_history
                WHERE product_id = p.product_id
                ORDER BY changed_at DESC, id DESC LIMIT 1) as last_price_change,
               (SELECT CASE
                    WHEN COALESCE(new_retail, 0) > COALESCE(old_retail, 0) THEN 'up'
                    WHEN COALESCE(new_retail, 0) < COALESCE(old_retail, 0) THEN 'down'
                    WHEN COALESCE(new_wholesale, 0) > COALESCE(old_wholesale, 0) THEN 'up'
                    WHEN COALESCE(new_wholesale, 0) < COALESCE(old_wholesale, 0) THEN 'down'
                    ELSE 'none'
                END
                FROM price_history
                WHERE product_id = p.product_id
                ORDER BY changed_at DESC, id DESC LIMIT 1) as last_price_direction
        FROM products p
        WHERE p.id = ?
    """, (product_pk,)).fetchone()
    conn.close()
    if not row:
        return None
    product = _row_to_dict(row)
    if include_internal:
        product.update(_admin_product_values(row))
    return product


def _admin_product_values(row):
    return {
        "Base Price": row["base_price"],
        "Actual Base": row["actual_base"],
        "B2C": row["b2c"],
        "Sellable": bool(row["sellable"]),
        "Risk %": row["risk_pct"],
    }


def get_product_by_business_id(product_id_slug):
    """Look up a product by its business Product ID, ignoring spaces on
    both sides - so URL slugs like 'GTM-0001' correctly match DB values
    stored in the canonical 'GTM - 0001' form. Used by the /product/<id>
    detail page route."""
    normalized = (product_id_slug or "").replace(" ", "").strip()
    if not normalized:
        return None

    conn = get_db_connection()
    row = conn.execute("""
        SELECT p.*,
               (SELECT changed_at FROM price_history
                WHERE product_id = p.product_id
                ORDER BY changed_at DESC, id DESC LIMIT 1) as last_price_change,
               (SELECT CASE
                    WHEN COALESCE(new_retail, 0) > COALESCE(old_retail, 0) THEN 'up'
                    WHEN COALESCE(new_retail, 0) < COALESCE(old_retail, 0) THEN 'down'
                    WHEN COALESCE(new_wholesale, 0) > COALESCE(old_wholesale, 0) THEN 'up'
                    WHEN COALESCE(new_wholesale, 0) < COALESCE(old_wholesale, 0) THEN 'down'
                    ELSE 'none'
                END
                FROM price_history
                WHERE product_id = p.product_id
                ORDER BY changed_at DESC, id DESC LIMIT 1) as last_price_direction
        FROM products p
        WHERE REPLACE(p.product_id, ' ', '') = ? COLLATE NOCASE
          AND COALESCE(p.sellable, 1) = 1
          AND (
              p.supplier IS NULL OR TRIM(p.supplier) = ''
              OR p.supplier NOT IN (
                  SELECT supplier FROM supplier_state WHERE closed = 1
              )
          )
    """, (normalized,)).fetchone()
    conn.close()
    return _row_to_dict(row) if row else None


def get_price_history(product_id, limit=100):
    """All logged price changes for a given catalog Product ID (business
    key, e.g. 'GTM - 0001'), most recent first. Filters by current generation
    to avoid showing history from previous products that reused the same ID."""
    conn = get_db_connection()

    # Get current generation for this product_id
    gen_row = conn.execute(
        "SELECT generation FROM products WHERE product_id = ?",
        (product_id,)
    ).fetchone()
    generation = gen_row["generation"] if gen_row and "generation" in gen_row.keys() else 1

    rows = conn.execute(
        """
        SELECT * FROM price_history
        WHERE product_id = ? AND generation = ?
        ORDER BY changed_at DESC, id DESC
        LIMIT ?
        """,
        (product_id, generation, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_recent_price_changes(limit=50):
    """Most recent price changes across all products - handy for an admin
    'recent activity' feed. Shows only current generation history."""
    conn = get_db_connection()
    rows = conn.execute(
        """
        SELECT ph.* FROM price_history ph
        JOIN products p ON ph.product_id = p.product_id AND ph.generation = p.generation
        ORDER BY ph.changed_at DESC, ph.id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_recent_activity(limit=30, before_id=None):
    """Recent activity for the notification bell: new products + price
    changes, most recent first. Backs GET /api/activity.

    before_id powers the panel's "See more" button: a cursor (not a
    page-number OFFSET) so that a new activity_log row inserted between
    two "See more" clicks can't shift already-seen rows into view again
    or skip one - each page just asks for "everything older than the
    last id I already have".

    Only shows activity for current generation of each product (filters out
    history from previous products that reused the same Product ID)."""
    conn = get_db_connection()

    if before_id:
        rows = conn.execute(
            """
            SELECT al.* FROM activity_log al
            JOIN products p ON al.product_id = p.product_id AND al.generation = p.generation
            WHERE al.id < ?
            ORDER BY al.id DESC
            LIMIT ?
            """,
            (before_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT al.* FROM activity_log al
            JOIN products p ON al.product_id = p.product_id AND al.generation = p.generation
            ORDER BY al.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    conn.close()
    return [dict(r) for r in rows]


def get_latest_activity_id():
    """Cheap 'what's the highest activity_log id right now' check - used
    by app.py to snapshot the id right before a write, so it can tell
    afterwards whether that write actually logged anything (and if so,
    exactly which rows) without re-deriving the same diff logic
    _log_price_change/_log_status_change already apply internally."""
    conn = get_db_connection()
    row = conn.execute("SELECT MAX(id) AS m FROM activity_log").fetchone()
    conn.close()
    return row["m"] or 0


def get_activity_after(after_id, limit=500):
    """Everything logged after a given id, oldest first - pairs with
    get_latest_activity_id() to tell app.py exactly what a write just
    produced, so it can decide what to push.

    Only shows activity for current generation of each product."""
    conn = get_db_connection()
    rows = conn.execute(
        """
        SELECT al.* FROM activity_log al
        JOIN products p ON al.product_id = p.product_id AND al.generation = p.generation
        WHERE al.id > ?
        ORDER BY al.id ASC
        LIMIT ?
        """,
        (after_id, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_stats():
    conn = get_db_connection()

    total = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
    categories = conn.execute(
        "SELECT COUNT(DISTINCT category) AS c FROM products"
    ).fetchone()["c"]
    instock = conn.execute(
        "SELECT COUNT(*) AS c FROM products WHERE status = 'In Stock'"
    ).fetchone()["c"]
    outofstock = conn.execute(
        "SELECT COUNT(*) AS c FROM products WHERE status = 'Out Of Stock'"
    ).fetchone()["c"]

    conn.close()

    return {
        "products": total,
        "categories": categories,
        "instock": instock,
        "outofstock": outofstock,
    }


def create_mobile_catalog_snapshot():
    """Persist and return an immutable, public-safe catalog price snapshot."""
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT id, product_id, product_name, upc, unit, retail, wholesale,
               category, status, description, generation
        FROM products
        ORDER BY id ASC
    """).fetchall()
    products = [dict(row) for row in rows]
    payload_json = json.dumps(products, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    snapshot_id = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    conn.execute(
        "INSERT OR IGNORE INTO catalog_snapshots (snapshot_id, payload_json) VALUES (?, ?)",
        (snapshot_id, payload_json),
    )
    conn.commit()
    conn.close()

    public_products = [
        {key: value for key, value in product.items() if key != "generation"}
        for product in products
    ]
    return {
        "snapshot_id": snapshot_id,
        "products": public_products,
        "outlets": get_public_outlets(),
    }


def get_mobile_rep_by_username(username):
    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM sales_reps WHERE LOWER(mobile_username) = LOWER(?)",
        (username,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_mobile_rep_by_token_hash(token_hash):
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT id, code, name, active, mobile_username
        FROM sales_reps
        WHERE mobile_token_hash = ? AND active = 1
        """,
        (token_hash,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def set_mobile_token_hash(
    rep_id,
    token_hash,
    *,
    device_name="",
    user_agent="",
):
    device_name = str(device_name or "").strip()[:40] or "Mobile device"
    user_agent = str(user_agent or "").strip()[:500]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = get_db_connection()
    conn.execute(
        """
        UPDATE sales_reps
        SET mobile_token_hash = ?, mobile_device_name = ?, mobile_user_agent = ?,
            mobile_session_started_at = ?, mobile_last_seen_at = ?
        WHERE id = ? AND active = 1
        """,
        (token_hash, device_name, user_agent, now, now, rep_id),
    )
    conn.commit()
    conn.close()


def touch_mobile_device(token_hash):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    conn = get_db_connection()
    conn.execute(
        """
        UPDATE sales_reps
        SET mobile_last_seen_at = ?
        WHERE mobile_token_hash = ? AND active = 1
          AND (mobile_last_seen_at IS NULL OR mobile_last_seen_at < ?)
        """,
        (now.isoformat(timespec="seconds"), token_hash, cutoff),
    )
    conn.commit()
    conn.close()


def get_mobile_device_sessions():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT r.id AS rep_id, r.code, r.name, r.mobile_username,
                   r.mobile_device_name, r.mobile_user_agent,
                   r.mobile_session_started_at, r.mobile_last_seen_at,
                   gps.result AS last_attempt_result,
                   gps.created_at AS last_gps_attempt_at,
                   CASE
                     WHEN gps.id IS NULL THEN 'No delivery attempt'
                     WHEN gps.latitude IS NOT NULL AND gps.longitude IS NOT NULL
                       THEN 'Location captured'
                     ELSE 'Location not captured'
                   END AS last_gps_status
            FROM sales_reps r
            LEFT JOIN (
                SELECT a.id, a.rep_id, a.result, a.created_at,
                       a.latitude, a.longitude
                FROM delivery_attempts a
                WHERE a.id = (
                    SELECT MAX(latest.id)
                    FROM delivery_attempts latest
                    WHERE latest.rep_id = a.rep_id
                )
            ) gps ON gps.rep_id = r.id
            WHERE r.active = 1 AND r.mobile_token_hash IS NOT NULL
            ORDER BY r.name COLLATE NOCASE, r.id
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def rename_mobile_device(rep_id, device_name):
    device_name = str(device_name or "").strip()
    if not device_name or len(device_name) > 40:
        raise ValueError("Device name is required and must be 40 characters or fewer.")
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE sales_reps SET mobile_device_name = ?
        WHERE id = ? AND active = 1 AND mobile_token_hash IS NOT NULL
        """,
        (device_name, rep_id),
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def revoke_mobile_session(rep_id):
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE sales_reps
        SET mobile_token_hash = NULL, mobile_device_name = '',
            mobile_user_agent = '', mobile_session_started_at = NULL,
            mobile_last_seen_at = NULL
        WHERE id = ? AND mobile_token_hash IS NOT NULL
        """,
        (rep_id,),
    )
    conn.commit()
    revoked = cursor.rowcount > 0
    conn.close()
    return revoked


def _normalise_outlet_text(value):
    return " ".join(str(value or "").split()).casefold()


OUTLET_DUPLICATE_RADIUS_METERS = 100
OFFICE_PROXIMITY_RADIUS_METERS = 20


def _outlet_distance_meters(first, second):
    coordinates = (
        first.get("lat"),
        first.get("lng"),
        second.get("lat"),
        second.get("lng"),
    )
    if any(value is None for value in coordinates):
        return None
    latitude_a, longitude_a, latitude_b, longitude_b = map(float, coordinates)
    if not all(math.isfinite(value) for value in (latitude_a, longitude_a, latitude_b, longitude_b)):
        return None
    if not (-90 <= latitude_a <= 90 and -90 <= latitude_b <= 90):
        return None
    if not (-180 <= longitude_a <= 180 and -180 <= longitude_b <= 180):
        return None

    latitude_delta = math.radians(latitude_b - latitude_a)
    longitude_delta = math.radians(longitude_b - longitude_a)
    haversine = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(math.radians(latitude_a))
        * math.cos(math.radians(latitude_b))
        * math.sin(longitude_delta / 2) ** 2
    )
    return 2 * 6_371_000 * math.asin(min(1, math.sqrt(haversine)))


def _office_point(conn):
    rows = {
        row["setting_key"]: row["setting_value"]
        for row in conn.execute(
            """
            SELECT setting_key, setting_value FROM business_settings
            WHERE setting_key IN ('office_latitude', 'office_longitude')
            """
        ).fetchall()
    }
    raw_latitude = rows.get("office_latitude", "")
    raw_longitude = rows.get("office_longitude", "")
    if not raw_latitude and not raw_longitude:
        return None
    try:
        latitude = float(raw_latitude)
        longitude = float(raw_longitude)
    except (TypeError, ValueError) as exc:
        raise ValueError("The saved office coordinates are invalid; update them in outlet GPS settings.") from exc
    if (
        not math.isfinite(latitude)
        or not math.isfinite(longitude)
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        raise ValueError("The saved office coordinates are invalid; update them in outlet GPS settings.")
    return {"lat": latitude, "lng": longitude}


def _location_is_near_office(conn, location):
    if not location or location.get("latitude") is None or location.get("longitude") is None:
        return False
    office = _office_point(conn)
    if office is None:
        return False
    distance = _outlet_distance_meters(
        {"lat": location["latitude"], "lng": location["longitude"]},
        office,
    )
    return distance is not None and distance <= OFFICE_PROXIMITY_RADIUS_METERS


def get_outlet_location_settings():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT setting_key, setting_value
            FROM business_settings
            WHERE setting_key IN (
                'outlet_duplicate_radius_m', 'office_latitude', 'office_longitude'
            )
            """
        ).fetchall()
    finally:
        conn.close()
    values = {row["setting_key"]: row["setting_value"] for row in rows}
    office_latitude = values.get("office_latitude")
    office_longitude = values.get("office_longitude")
    return {
        "duplicate_radius_m": int(
            values.get("outlet_duplicate_radius_m", OUTLET_DUPLICATE_RADIUS_METERS)
        ),
        "office_latitude": float(office_latitude) if office_latitude else None,
        "office_longitude": float(office_longitude) if office_longitude else None,
    }


def save_outlet_location_settings(
    duplicate_radius_m, office_latitude="", office_longitude="", *, actor=""
):
    try:
        if isinstance(duplicate_radius_m, bool):
            raise ValueError
        radius_value = float(duplicate_radius_m)
    except (TypeError, ValueError) as exc:
        raise ValueError("Duplicate radius must be a whole number of meters.") from exc
    if not math.isfinite(radius_value) or not radius_value.is_integer():
        raise ValueError("Duplicate radius must be a whole number of meters.")
    duplicate_radius_m = int(radius_value)
    if not 0 <= duplicate_radius_m <= 5000:
        raise ValueError("Duplicate radius must be between 0 and 5,000 meters.")

    raw_latitude = str(office_latitude or "").strip()
    raw_longitude = str(office_longitude or "").strip()
    if bool(raw_latitude) != bool(raw_longitude):
        raise ValueError("Enter both office coordinates or leave both blank.")
    if raw_latitude:
        try:
            office_latitude = float(raw_latitude)
            office_longitude = float(raw_longitude)
        except ValueError as exc:
            raise ValueError("Office coordinates must be valid numbers.") from exc
        if (
            not math.isfinite(office_latitude)
            or not math.isfinite(office_longitude)
            or not -90 <= office_latitude <= 90
            or not -180 <= office_longitude <= 180
        ):
            raise ValueError("Office coordinates are outside valid latitude/longitude ranges.")
        office_latitude = str(office_latitude)
        office_longitude = str(office_longitude)
    else:
        office_latitude = ""
        office_longitude = ""

    settings = {
        "outlet_duplicate_radius_m": str(duplicate_radius_m),
        "office_latitude": office_latitude,
        "office_longitude": office_longitude,
    }
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for key, value in settings.items():
            conn.execute(
                """
                INSERT INTO business_settings (setting_key, setting_value, updated_by)
                VALUES (?, ?, ?)
                ON CONFLICT(setting_key) DO UPDATE SET
                    setting_value = excluded.setting_value,
                    updated_by = excluded.updated_by,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, value, str(actor or "")[:120]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_ui_theme():
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT setting_value FROM business_settings
            WHERE setting_key = 'ui_theme'
            """
        ).fetchone()
    finally:
        conn.close()

    theme_id = row["setting_value"] if row else DEFAULT_THEME
    theme = THEME_PRESETS.get(theme_id)
    if theme is None:
        raise RuntimeError(f"Unknown saved UI theme: {theme_id!r}.")
    return {"id": theme_id, **theme}


def save_ui_theme(theme_id, *, actor=""):
    if not isinstance(theme_id, str) or theme_id not in THEME_PRESETS:
        raise ValueError("Choose one of the available color themes.")

    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO business_settings (setting_key, setting_value, updated_by)
            VALUES ('ui_theme', ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                setting_value = excluded.setting_value,
                updated_by = excluded.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (theme_id, str(actor or "")[:120]),
        )
        conn.commit()
    finally:
        conn.close()


def get_leader_prices_enabled():
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT setting_value FROM business_settings "
            "WHERE setting_key = 'leader_prices_enabled'"
        ).fetchone()
        return row is None or row["setting_value"] != "0"
    finally:
        conn.close()


def set_leader_prices_enabled(enabled, *, actor=""):
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO business_settings(setting_key, setting_value, updated_by)
            VALUES ('leader_prices_enabled', ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                setting_value = excluded.setting_value,
                updated_by = excluded.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            ("1" if enabled else "0", str(actor or "")[:120]),
        )
        conn.commit()
    finally:
        conn.close()


def get_leader_price_products(search="", category=""):
    search = str(search or "").strip()
    category = str(category or "").strip()
    conn = get_db_connection()
    try:
        query = (
            "SELECT product_id, product_name, category, unit, upc, "
            "base_price, retail, wholesale, status FROM products WHERE 1 = 1"
        )
        params = []
        if search:
            query += " AND (product_name LIKE ? OR product_id LIKE ?)"
            params.extend((f"%{search}%", f"%{search}%"))
        if category:
            query += " AND category = ?"
            params.append(category)
        query += " ORDER BY category COLLATE NOCASE, product_name COLLATE NOCASE"
        products = [
            dict(row) for row in conn.execute(query, params).fetchall()
        ]
        categories = [
            row["category"] for row in conn.execute(
                "SELECT DISTINCT category FROM products "
                "WHERE TRIM(COALESCE(category, '')) != '' "
                "ORDER BY category COLLATE NOCASE"
            ).fetchall()
        ]
        return products, categories
    finally:
        conn.close()


def get_business_profile():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT setting_key, setting_value FROM business_settings "
            "WHERE setting_key IN ('biz_name', 'biz_address', 'biz_phones', "
            "'voucher_pay_unpaid', 'voucher_thanks')"
        ).fetchall()
        stored = {row["setting_key"]: row["setting_value"] for row in rows}
        return {
            "name": stored.get("biz_name", BUSINESS_PROFILE_DEFAULTS["name"]),
            "address": stored.get(
                "biz_address", BUSINESS_PROFILE_DEFAULTS["address"]
            ),
            "phones": stored.get("biz_phones", BUSINESS_PROFILE_DEFAULTS["phones"]),
            "pay_unpaid": stored.get(
                "voucher_pay_unpaid", BUSINESS_PROFILE_DEFAULTS["pay_unpaid"]
            ),
            "thanks": stored.get(
                "voucher_thanks", BUSINESS_PROFILE_DEFAULTS["thanks"]
            ),
        }
    finally:
        conn.close()


def save_business_profile(values, *, actor=""):
    fields = {
        "name": ("biz_name", 120),
        "address": ("biz_address", 240),
        "phones": ("biz_phones", 160),
        "pay_unpaid": ("voucher_pay_unpaid", 240),
        "thanks": ("voucher_thanks", 240),
    }
    cleaned = {}
    for name, (_setting_key, max_length) in fields.items():
        value = values.get(name, "")
        if not isinstance(value, str):
            raise ValueError(f"{name.replace('_', ' ').capitalize()} must be text.")
        value = value.strip()
        if name == "name" and not value:
            raise ValueError("Business name is required.")
        if len(value) > max_length:
            raise ValueError(
                f"{name.replace('_', ' ').capitalize()} cannot exceed {max_length} characters."
            )
        cleaned[name] = value
    conn = get_db_connection()
    try:
        conn.execute("BEGIN")
        for name, (setting_key, _max_length) in fields.items():
            conn.execute(
                """
                INSERT INTO business_settings(setting_key, setting_value, updated_by)
                VALUES (?, ?, ?)
                ON CONFLICT(setting_key) DO UPDATE SET
                    setting_value = excluded.setting_value,
                    updated_by = excluded.updated_by,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (setting_key, cleaned[name], str(actor or "")[:120]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_delivery_gps_settings():
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT setting_value FROM business_settings
            WHERE setting_key = 'delivery_gps_mismatch_m'
            """
        ).fetchone()
    finally:
        conn.close()
    threshold = int(row["setting_value"]) if row else 200
    return {"mismatch_threshold_m": max(20, min(threshold, 10_000))}


def save_delivery_gps_settings(mismatch_threshold_m, *, actor=""):
    try:
        if isinstance(mismatch_threshold_m, bool):
            raise ValueError
        threshold_value = float(mismatch_threshold_m)
    except (TypeError, ValueError) as exc:
        raise ValueError("GPS mismatch threshold must be a whole number of meters.") from exc
    if not math.isfinite(threshold_value) or not threshold_value.is_integer():
        raise ValueError("GPS mismatch threshold must be a whole number of meters.")
    mismatch_threshold_m = int(threshold_value)
    if not 20 <= mismatch_threshold_m <= 10_000:
        raise ValueError("GPS mismatch threshold must be between 20 and 10,000 meters.")

    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO business_settings (setting_key, setting_value, updated_by)
            VALUES ('delivery_gps_mismatch_m', ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                setting_value = excluded.setting_value,
                updated_by = excluded.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (str(mismatch_threshold_m), str(actor or "")[:120]),
        )
        conn.commit()
    finally:
        conn.close()


def _resolve_outlet_id(conn, outlet_name, *, create_if_missing=True):
    normalized = _normalise_outlet_text(outlet_name)
    if not normalized:
        return None

    matches = set()
    for row in conn.execute("SELECT id, name FROM outlets").fetchall():
        if _normalise_outlet_text(row["name"]) == normalized:
            matches.add(row["id"])
    for row in conn.execute("SELECT outlet_id, alias FROM outlet_aliases").fetchall():
        if _normalise_outlet_text(row["alias"]) == normalized:
            matches.add(row["outlet_id"])

    if len(matches) == 1:
        return matches.pop()
    if matches or not create_if_missing:
        return None

    cursor = conn.execute("INSERT INTO outlets (name) VALUES (?)", (str(outlet_name).strip(),))
    return cursor.lastrowid


def get_all_outlets():
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT o.*,
               COUNT(DISTINCT ord.id) AS order_count,
               COALESCE(SUM(ord.total_retail), 0) AS total_sales,
               MAX(ord.created_at) AS last_order_at
        FROM outlets o
        LEFT JOIN orders ord ON ord.outlet_id = o.id
        GROUP BY o.id
        ORDER BY o.name COLLATE NOCASE, o.area COLLATE NOCASE
    """).fetchall()
    outlets = [dict(row) for row in rows]
    aliases = conn.execute(
        "SELECT outlet_id, alias FROM outlet_aliases ORDER BY alias COLLATE NOCASE"
    ).fetchall()
    conn.close()

    aliases_by_outlet = {}
    for alias in aliases:
        aliases_by_outlet.setdefault(alias["outlet_id"], []).append(alias["alias"])
    for outlet in outlets:
        outlet["aliases"] = aliases_by_outlet.get(outlet["id"], [])
    return outlets


def get_quiet_outlets(as_of=None, min_days=30, limit=8):
    as_of_value = str(as_of or date.today().isoformat())
    try:
        as_of_date = date.fromisoformat(as_of_value)
    except ValueError:
        raise ValueError("As-of date must use YYYY-MM-DD format.") from None
    if as_of_date.isoformat() != as_of_value:
        raise ValueError("As-of date must use YYYY-MM-DD format.")
    if isinstance(min_days, bool) or not isinstance(min_days, int) or min_days < 1:
        raise ValueError("Minimum quiet period must be a positive number of days.")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("Outlet result limit must be a positive integer.")

    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT outlet.id, outlet.name, MAX(order_row.created_at) AS last_order_at
            FROM outlets outlet
            JOIN orders order_row ON order_row.outlet_id = outlet.id
            WHERE order_row.status != 'Cancelled'
            GROUP BY outlet.id
            """
        ).fetchall()
    finally:
        conn.close()

    quiet = []
    for row in rows:
        last_order_value = str(row["last_order_at"] or "")[:10]
        try:
            last_order_date = date.fromisoformat(last_order_value)
        except ValueError:
            raise ValueError(
                f"Outlet {row['id']} has an invalid last order date."
            ) from None
        days = (as_of_date - last_order_date).days
        if days >= min_days:
            quiet.append({
                "id": row["id"],
                "name": row["name"],
                "last_order_date": last_order_date.isoformat(),
                "days_since_last_order": days,
            })
    quiet.sort(
        key=lambda outlet: (-outlet["days_since_last_order"], outlet["name"].casefold())
    )
    return quiet[:limit]


def get_outlet_merge_candidates(*, include_dismissed=False):
    duplicate_radius_m = get_outlet_location_settings()["duplicate_radius_m"]
    outlets = get_all_outlets()
    outlet_by_id = {outlet["id"]: outlet for outlet in outlets}
    conn = get_db_connection()
    dismissed_pairs = {
        (row["outlet_a_id"], row["outlet_b_id"])
        for row in conn.execute(
            "SELECT outlet_a_id, outlet_b_id FROM outlet_duplicate_decisions"
        ).fetchall()
    }
    conn.close()
    labels = {}
    for outlet in outlets:
        outlet_labels = [(outlet["name"], "name")]
        outlet_labels.extend((alias, "alias") for alias in outlet["aliases"])
        for value, label_type in outlet_labels:
            normalized = _normalise_outlet_text(value)
            if normalized:
                labels.setdefault(normalized, {}).setdefault(
                    outlet["id"], set()
                ).add(label_type)

    candidates = {}
    for owners in labels.values():
        outlet_ids = sorted(owners)
        for index, first_id in enumerate(outlet_ids):
            for second_id in outlet_ids[index + 1:]:
                pair = (first_id, second_id)
                if "name" in owners[first_id] and "name" in owners[second_id]:
                    reason = "Same outlet name"
                elif "name" in owners[first_id] or "name" in owners[second_id]:
                    reason = "Name matches another outlet's alias"
                else:
                    reason = "Shared alias"
                candidates.setdefault(pair, set()).add(reason)

    for index, first in enumerate(outlets):
        for second in outlets[index + 1:]:
            distance = _outlet_distance_meters(first, second)
            if distance is not None and duplicate_radius_m > 0 and distance <= duplicate_radius_m:
                pair = tuple(sorted((first["id"], second["id"])))
                candidates.setdefault(pair, set()).add(
                    f"GPS pins within {duplicate_radius_m} m ({distance:.0f} m apart)"
                )

    result = []
    for (first_id, second_id), reasons in candidates.items():
        dismissed = (first_id, second_id) in dismissed_pairs
        if dismissed and not include_dismissed:
            continue
        result.append({
            "left": outlet_by_id[first_id],
            "right": outlet_by_id[second_id],
            "reasons": sorted(reasons),
            "dismissed": dismissed,
        })
    return sorted(
        result,
        key=lambda candidate: (
            candidate["left"]["name"].casefold(),
            candidate["left"]["area"].casefold(),
            candidate["right"]["name"].casefold(),
            candidate["right"]["area"].casefold(),
        ),
    )


def set_outlet_duplicate_dismissed(first_outlet_id, second_outlet_id, dismissed, *, actor=""):
    if first_outlet_id == second_outlet_id:
        raise ValueError("Choose two different outlets.")
    outlet_a_id, outlet_b_id = sorted((first_outlet_id, second_outlet_id))
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing_ids = {
            row["id"] for row in conn.execute(
                "SELECT id FROM outlets WHERE id IN (?, ?)",
                (outlet_a_id, outlet_b_id),
            ).fetchall()
        }
        if existing_ids != {outlet_a_id, outlet_b_id}:
            raise ValueError("Both outlets must exist.")
        if dismissed:
            conn.execute(
                """
                INSERT INTO outlet_duplicate_decisions
                    (outlet_a_id, outlet_b_id, decided_by)
                VALUES (?, ?, ?)
                ON CONFLICT(outlet_a_id, outlet_b_id) DO UPDATE SET
                    decided_by = excluded.decided_by,
                    decided_at = CURRENT_TIMESTAMP
                """,
                (outlet_a_id, outlet_b_id, str(actor or "")[:120]),
            )
        else:
            conn.execute(
                """
                DELETE FROM outlet_duplicate_decisions
                WHERE outlet_a_id = ? AND outlet_b_id = ?
                """,
                (outlet_a_id, outlet_b_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reset_outlet_location(outlet_id):
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE outlets
            SET lat = NULL, lng = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (outlet_id,),
        )
        if cursor.rowcount == 0:
            raise ValueError("Outlet not found.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_outlet(outlet_id):
    conn = get_db_connection()
    row = conn.execute("SELECT * FROM outlets WHERE id = ?", (outlet_id,)).fetchone()
    if row is None:
        conn.close()
        return None

    outlet = dict(row)
    outlet["aliases"] = [
        dict(row) for row in conn.execute(
            "SELECT id, alias FROM outlet_aliases WHERE outlet_id = ? ORDER BY alias COLLATE NOCASE",
            (outlet_id,),
        ).fetchall()
    ]
    outlet["orders"] = [
        dict(order) for order in conn.execute("""
            SELECT id, rep_name, outlet_name, status, total_retail, created_at
            FROM orders WHERE outlet_id = ?
            ORDER BY created_at DESC, id DESC LIMIT 50
        """, (outlet_id,)).fetchall()
    ]
    outlet["visits"] = [
        dict(visit) for visit in conn.execute("""
            SELECT rep_name, visit_type, visited_at, order_id, note,
                   latitude, longitude, accuracy
            FROM outlet_visits WHERE outlet_id = ?
            ORDER BY visited_at DESC, id DESC LIMIT 50
        """, (outlet_id,)).fetchall()
    ]
    outlet["merged_sources"] = [
        dict(merge) for merge in conn.execute("""
            SELECT source_outlet_id, source_name, source_profile_json,
                   merged_by, merged_at
            FROM outlet_merge_log
            WHERE target_outlet_id = ?
            ORDER BY id DESC
        """, (outlet_id,)).fetchall()
    ]
    for merge in outlet["merged_sources"]:
        merge["source_profile"] = json.loads(merge.pop("source_profile_json"))
    conn.close()
    return outlet


def get_shop_account_for_outlet(outlet_id):
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT id, outlet_id, username, active, created_at, updated_at
        FROM shop_accounts WHERE outlet_id = ?
        """,
        (outlet_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def shop_price_tier(shop_type):
    outlet_tiers = {
        "retail": "retail",
        "cosmetics": "retail",
        "cold_drinks": "retail",
        "coffee": "retail",
        "tea": "retail",
        "food_variety": "retail",
        "snack": "retail",
        "restaurant": "retail",
        "entertainment": "retail",
        "wholesale": "wholesale",
        "area_wholesale": "wholesale",
        "cosmetics_wholesale": "wholesale",
        "trading": "wholesale",
    }
    return outlet_tiers.get(str(shop_type or "").strip())


def _login_attempt_keys(username, remote_addr):
    username_value = str(username or "").strip().casefold()[:256]
    ip_value = str(remote_addr or "")[:128]
    return (
        hashlib.sha256(username_value.encode("utf-8")).hexdigest(),
        hashlib.sha256(ip_value.encode("utf-8")).hexdigest(),
    )


def _login_attempt_epoch(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(timedelta(hours=6, minutes=30)))
        return parsed.timestamp()


def is_login_locked(scope, username, remote_addr, *, now=None):
    scope = str(scope or "").strip().lower()
    if not scope or len(scope) > 32:
        raise ValueError("A valid login rate-limit scope is required.")
    username_key, ip_key = _login_attempt_keys(username, remote_addr)
    now = time.time() if now is None else float(now)
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT locked_until FROM auth_login_attempts
            WHERE scope = ? AND username_key = ? AND ip_key = ?
            """,
            (scope, username_key, ip_key),
        ).fetchone()
        return bool(row and row["locked_until"] and row["locked_until"] > now)
    finally:
        conn.close()


def record_login_failure(
    scope, username, remote_addr, *, threshold=5, now=None
):
    scope = str(scope or "").strip().lower()
    if not scope or len(scope) > 32:
        raise ValueError("A valid login rate-limit scope is required.")
    try:
        threshold = int(threshold)
    except (TypeError, ValueError):
        raise ValueError("Login failure threshold must be a positive integer.") from None
    if threshold < 1:
        raise ValueError("Login failure threshold must be a positive integer.")
    username_key, ip_key = _login_attempt_keys(username, remote_addr)
    now = time.time() if now is None else float(now)
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            """
            SELECT failed_attempts FROM auth_login_attempts
            WHERE scope = ? AND username_key = ? AND ip_key = ?
            """,
            (scope, username_key, ip_key),
        ).fetchone()
        failures = int(previous["failed_attempts"] if previous else 0) + 1
        locked_until = None
        if failures >= threshold:
            backoff = min(30 * (2 ** min(failures - threshold, 10)), 900)
            locked_until = now + backoff
        conn.execute(
            """
            INSERT INTO auth_login_attempts
                (scope, username_key, ip_key, failed_attempts, locked_until, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, username_key, ip_key) DO UPDATE SET
                failed_attempts = excluded.failed_attempts,
                locked_until = excluded.locked_until,
                updated_at = excluded.updated_at
            """,
            (scope, username_key, ip_key, failures, locked_until, now),
        )
        conn.commit()
        return locked_until
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def clear_login_failures(scope, username, remote_addr):
    scope = str(scope or "").strip().lower()
    if not scope or len(scope) > 32:
        raise ValueError("A valid login rate-limit scope is required.")
    username_key, ip_key = _login_attempt_keys(username, remote_addr)
    conn = get_db_connection()
    try:
        conn.execute(
            """
            DELETE FROM auth_login_attempts
            WHERE scope = ? AND username_key = ? AND ip_key = ?
            """,
            (scope, username_key, ip_key),
        )
        conn.commit()
    finally:
        conn.close()


def is_shop_login_locked(username, remote_addr, *, now=None):
    return is_login_locked("shop", username, remote_addr, now=now)


def record_shop_login_failure(username, remote_addr, *, now=None):
    return record_login_failure("shop", username, remote_addr, now=now)


def clear_shop_login_failures(username, remote_addr):
    clear_login_failures("shop", username, remote_addr)


def is_staff_login_locked(username, remote_addr, *, now=None):
    return is_login_locked("staff", username, remote_addr, now=now)


def record_staff_login_failure(username, remote_addr, *, now=None):
    return record_login_failure("staff", username, remote_addr, now=now)


def clear_staff_login_failures(username, remote_addr):
    clear_login_failures("staff", username, remote_addr)


def get_shop_account_for_login(username):
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT a.id, a.outlet_id, a.username, a.password_hash, a.active,
               a.session_version, o.name AS outlet_name, o.shop_type
        FROM shop_accounts a
        JOIN outlets o ON o.id = a.outlet_id
        WHERE a.username = ? COLLATE NOCASE
        """,
        (str(username or "").strip(),),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_shop_account_by_id(account_id):
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT a.id, a.outlet_id, a.username, a.active, a.session_version,
               o.name AS outlet_name, o.area AS outlet_area, o.shop_type
        FROM shop_accounts a
        JOIN outlets o ON o.id = a.outlet_id
        WHERE a.id = ?
        """,
        (account_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def save_shop_account(
    outlet_id, username, password_hash, active=True, *, actor=""
):
    username = str(username or "").strip()
    password_hash = str(password_hash or "").strip()
    actor = str(actor or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", username):
        raise ValueError("Shop username must be 3-64 letters, numbers, dots, dashes, or underscores.")
    if password_hash and len(password_hash) > 512:
        raise ValueError("A valid password is required.")
    if len(actor) > 120:
        raise ValueError("Creator name is too long.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        outlet = conn.execute(
            "SELECT id, name, shop_type FROM outlets WHERE id = ?",
            (outlet_id,),
        ).fetchone()
        if outlet is None:
            raise ValueError("Outlet not found.")
        if shop_price_tier(outlet["shop_type"]) is None:
            raise ValueError("Set a supported retail or wholesale outlet type first.")

        existing = conn.execute(
            "SELECT * FROM shop_accounts WHERE outlet_id = ?",
            (outlet_id,),
        ).fetchone()
        conflicting = conn.execute(
            "SELECT id FROM shop_accounts WHERE username = ? COLLATE NOCASE",
            (username,),
        ).fetchone()
        if conflicting and (existing is None or conflicting["id"] != existing["id"]):
            raise ValueError("That shop username is already in use.")
        if existing is None:
            if not password_hash:
                raise ValueError("Set a password of at least 8 characters.")
            cursor = conn.execute(
                """
                INSERT INTO shop_accounts
                    (outlet_id, username, password_hash, active, created_by)
                VALUES (?, ?, ?, ?, ?)
                """,
                (outlet_id, username, password_hash, int(bool(active)), actor),
            )
            account_id = cursor.lastrowid
        else:
            if username != existing["username"] and not password_hash:
                raise ValueError("Set a new password when changing the shop username.")
            password_hash = password_hash or existing["password_hash"]
            credentials_changed = (
                username != existing["username"]
                or password_hash != existing["password_hash"]
                or bool(active) != bool(existing["active"])
            )
            conn.execute(
                """
                UPDATE shop_accounts
                SET username = ?, password_hash = ?, active = ?,
                    session_version = session_version + ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    username,
                    password_hash,
                    int(bool(active)),
                    int(credentials_changed),
                    existing["id"],
                ),
            )
            account_id = existing["id"]
        conn.commit()
        return account_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_shop_credential(shop_account_id):
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT credential_data, sign_count, created_at, last_used_at
        FROM shop_credentials WHERE shop_account_id = ?
        """,
        (shop_account_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def create_shop_session(
    shop_account_id,
    session_version,
    token,
    lifetime_seconds,
    user_agent="",
):
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    expires_at = time.time() + max(int(lifetime_seconds), 60)
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        account = conn.execute(
            """
            SELECT id FROM shop_accounts
            WHERE id = ? AND active = 1 AND session_version = ?
            """,
            (shop_account_id, session_version),
        ).fetchone()
        if account is None:
            raise ValueError("Shop account session is no longer active.")
        conn.execute(
            """
            DELETE FROM shop_sessions
            WHERE shop_account_id = ? AND
                  (
                    revoked_at IS NOT NULL
                    OR expires_at <= ?
                    OR session_version != ?
                  )
            """,
            (shop_account_id, time.time(), session_version),
        )
        active = conn.execute(
            """
            SELECT 1 FROM shop_sessions
            WHERE shop_account_id = ? AND session_version = ?
              AND revoked_at IS NULL AND expires_at > ?
            LIMIT 1
            """,
            (shop_account_id, session_version, time.time()),
        ).fetchone()
        if active:
            raise ShopSessionLimitError(
                "This shop account is already signed in on another device."
            )
        conn.execute(
            """
            INSERT INTO shop_sessions
                (shop_account_id, token_hash, session_version, user_agent, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                shop_account_id,
                token_hash,
                session_version,
                str(user_agent or "")[:500],
                expires_at,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def touch_shop_session(shop_account_id, session_version, token):
    token_hash = hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE shop_sessions
        SET last_used_at = CURRENT_TIMESTAMP
        WHERE shop_account_id = ? AND token_hash = ?
          AND session_version = ? AND revoked_at IS NULL AND expires_at > ?
          AND EXISTS (
              SELECT 1 FROM shop_accounts a
              WHERE a.id = shop_sessions.shop_account_id
                AND a.active = 1 AND a.session_version = shop_sessions.session_version
          )
        """,
        (shop_account_id, token_hash, session_version, time.time()),
    )
    conn.commit()
    conn.close()
    return cursor.rowcount > 0


def get_shop_active_sessions(shop_account_id):
    conn = get_db_connection()
    rows = conn.execute(
        """
        SELECT s.id, s.device_name, s.user_agent, s.created_at,
               s.last_used_at, s.expires_at
        FROM shop_sessions s
        JOIN shop_accounts a ON a.id = s.shop_account_id
        WHERE s.shop_account_id = ? AND s.session_version = a.session_version
          AND s.revoked_at IS NULL AND s.expires_at > ? AND a.active = 1
        ORDER BY s.last_used_at DESC, s.id DESC
        """,
        (shop_account_id, time.time()),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_all_shop_active_sessions():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT s.id AS session_id, s.device_name, s.user_agent,
                   s.created_at, s.last_used_at, s.expires_at,
                   a.id AS shop_account_id, a.username, a.outlet_id,
                   o.name AS outlet_name
            FROM shop_sessions s
            JOIN shop_accounts a ON a.id = s.shop_account_id
            JOIN outlets o ON o.id = a.outlet_id
            WHERE s.session_version = a.session_version
              AND s.revoked_at IS NULL AND s.expires_at > ? AND a.active = 1
            ORDER BY s.last_used_at DESC, s.id DESC
            """,
            (time.time(),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def rename_shop_session(shop_account_id, session_id, device_name):
    device_name = str(device_name or "").strip()
    if len(device_name) > 40:
        raise ValueError("Device names must be 40 characters or fewer.")
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE shop_sessions
        SET device_name = ?
        WHERE id = ? AND shop_account_id = ? AND revoked_at IS NULL
          AND expires_at > ?
          AND session_version = (
              SELECT session_version FROM shop_accounts WHERE id = shop_account_id
          )
        """,
        (device_name or None, session_id, shop_account_id, time.time()),
    )
    conn.commit()
    renamed = cursor.rowcount > 0
    conn.close()
    return renamed


def revoke_shop_session(shop_account_id, session_id):
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE shop_sessions
        SET revoked_at = CURRENT_TIMESTAMP
        WHERE id = ? AND shop_account_id = ? AND revoked_at IS NULL
        """,
        (session_id, shop_account_id),
    )
    conn.commit()
    revoked = cursor.rowcount > 0
    conn.close()
    return revoked


def revoke_shop_session_token(shop_account_id, token):
    token_hash = hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()
    conn = get_db_connection()
    cursor = conn.execute(
        """
        UPDATE shop_sessions
        SET revoked_at = CURRENT_TIMESTAMP
        WHERE shop_account_id = ? AND token_hash = ? AND revoked_at IS NULL
        """,
        (shop_account_id, token_hash),
    )
    conn.commit()
    revoked = cursor.rowcount > 0
    conn.close()
    return revoked


def revoke_shop_sessions(shop_account_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE shop_sessions
            SET revoked_at = CURRENT_TIMESTAMP
            WHERE shop_account_id = ? AND revoked_at IS NULL
            """,
            (shop_account_id,),
        )
        cursor = conn.execute(
            """
            UPDATE shop_accounts
            SET session_version = session_version + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (shop_account_id,),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def issue_shop_setup_token(shop_account_id, token, *, actor=""):
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    actor = str(actor or "").strip()[:120]
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        account = conn.execute(
            "SELECT id, active FROM shop_accounts WHERE id = ?",
            (shop_account_id,),
        ).fetchone()
        if account is None or not account["active"]:
            raise ValueError("An active shop account is required.")
        conn.execute(
            "UPDATE shop_setup_tokens SET used = 1 WHERE shop_account_id = ? AND used = 0",
            (shop_account_id,),
        )
        conn.execute(
            "DELETE FROM shop_credentials WHERE shop_account_id = ?",
            (shop_account_id,),
        )
        conn.execute(
            """
            UPDATE shop_accounts
            SET session_version = session_version + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (shop_account_id,),
        )
        conn.execute(
            """
            INSERT INTO shop_setup_tokens
                (token_hash, shop_account_id, expires_at, created_by)
            VALUES (?, ?, ?, ?)
            """,
            (token_hash, shop_account_id, time.time() + 7 * 24 * 60 * 60, actor),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_shop_setup_details(token):
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT a.id, a.username, a.active, o.name AS outlet_name,
               t.expires_at
        FROM shop_setup_tokens t
        JOIN shop_accounts a ON a.id = t.shop_account_id
        JOIN outlets o ON o.id = a.outlet_id
        WHERE t.token_hash = ? AND t.used = 0 AND t.expires_at > ?
        """,
        (token_hash, time.time()),
    ).fetchone()
    conn.close()
    if row is None or not row["active"]:
        return None
    return dict(row)


def create_shop_webauthn_challenge(
    shop_account_id, purpose, challenge, state, *, setup_token=None
):
    if purpose not in {"login", "registration"}:
        raise ValueError("Invalid passkey challenge purpose.")
    if (purpose == "registration") != (setup_token is not None):
        raise ValueError("A setup link is required for registration challenges.")
    challenge_hash = hashlib.sha256(str(challenge).encode("utf-8")).hexdigest()
    setup_token_hash = (
        hashlib.sha256(str(setup_token).encode("utf-8")).hexdigest()
        if setup_token is not None
        else None
    )
    state_json = json.dumps(state)
    now = time.time()
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        account = conn.execute(
            "SELECT id, active FROM shop_accounts WHERE id = ?",
            (shop_account_id,),
        ).fetchone()
        if account is None or not account["active"]:
            raise ValueError("An active shop account is required.")
        if setup_token_hash is not None:
            setup = conn.execute(
                """
                SELECT 1 FROM shop_setup_tokens
                WHERE token_hash = ? AND shop_account_id = ?
                  AND used = 0 AND expires_at > ?
                """,
                (setup_token_hash, shop_account_id, now),
            ).fetchone()
            if setup is None:
                raise ValueError("The passkey setup link is invalid or expired.")
        conn.execute(
            "DELETE FROM shop_webauthn_challenges WHERE expires_at <= ?",
            (now,),
        )
        conn.execute(
            """
            INSERT INTO shop_webauthn_challenges
                (challenge_hash, shop_account_id, purpose, state_json,
                 setup_token_hash, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                challenge_hash,
                shop_account_id,
                purpose,
                state_json,
                setup_token_hash,
                now + 5 * 60,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def consume_shop_webauthn_challenge(
    shop_account_id, purpose, challenge, *, setup_token=None
):
    challenge_hash = hashlib.sha256(str(challenge).encode("utf-8")).hexdigest()
    setup_token_hash = (
        hashlib.sha256(str(setup_token).encode("utf-8")).hexdigest()
        if setup_token is not None
        else None
    )
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT state_json, setup_token_hash
            FROM shop_webauthn_challenges
            WHERE challenge_hash = ? AND shop_account_id = ?
              AND purpose = ? AND expires_at > ?
            """,
            (challenge_hash, shop_account_id, purpose, time.time()),
        ).fetchone()
        if (
            row is None
            or row["setup_token_hash"] != setup_token_hash
        ):
            conn.rollback()
            return None
        if setup_token_hash is not None:
            setup = conn.execute(
                """
                SELECT 1 FROM shop_setup_tokens
                WHERE token_hash = ? AND shop_account_id = ?
                  AND used = 0 AND expires_at > ?
                """,
                (setup_token_hash, shop_account_id, time.time()),
            ).fetchone()
            if setup is None:
                conn.execute(
                    "DELETE FROM shop_webauthn_challenges WHERE challenge_hash = ?",
                    (challenge_hash,),
                )
                conn.commit()
                return None
        conn.execute(
            "DELETE FROM shop_webauthn_challenges WHERE challenge_hash = ?",
            (challenge_hash,),
        )
        conn.commit()
        return json.loads(row["state_json"])
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def complete_shop_passkey(shop_account_id, token, credential_data, sign_count):
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        setup = conn.execute(
            """
            SELECT t.shop_account_id, a.active
            FROM shop_setup_tokens t
            JOIN shop_accounts a ON a.id = t.shop_account_id
            WHERE t.token_hash = ? AND t.used = 0 AND t.expires_at > ?
            """,
            (token_hash, time.time()),
        ).fetchone()
        if (
            setup is None
            or setup["shop_account_id"] != shop_account_id
            or not setup["active"]
        ):
            raise ValueError("The passkey setup link is invalid or expired.")
        if conn.execute(
            "SELECT 1 FROM shop_credentials WHERE shop_account_id = ?",
            (shop_account_id,),
        ).fetchone():
            raise ValueError("A passkey is already registered for this account.")
        conn.execute(
            """
            INSERT INTO shop_credentials
                (shop_account_id, credential_data, sign_count)
            VALUES (?, ?, ?)
            """,
            (shop_account_id, sqlite3.Binary(credential_data), int(sign_count or 0)),
        )
        conn.execute(
            "UPDATE shop_setup_tokens SET used = 1 WHERE token_hash = ?",
            (token_hash,),
        )
        conn.execute(
            """
            UPDATE shop_accounts
            SET session_version = session_version + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (shop_account_id,),
        )
        account = conn.execute(
            "SELECT id, session_version FROM shop_accounts WHERE id = ?",
            (shop_account_id,),
        ).fetchone()
        conn.commit()
        return dict(account)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_shop_passkey_sign_count(
    shop_account_id, expected_session_version, expected_count, new_count
):
    new_count = int(new_count or 0)
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        account = conn.execute(
            """
            SELECT id FROM shop_accounts
            WHERE id = ? AND active = 1 AND session_version = ?
            """,
            (shop_account_id, expected_session_version),
        ).fetchone()
        credential = conn.execute(
            """
            SELECT sign_count FROM shop_credentials
            WHERE shop_account_id = ?
            """,
            (shop_account_id,),
        ).fetchone()
        if account is None or credential is None:
            conn.rollback()
            return False
        current_count = int(credential["sign_count"] or 0)
        if (
            current_count != int(expected_count or 0)
            or (current_count > 0 and new_count <= current_count)
        ):
            conn.rollback()
            return False
        conn.execute(
            """
            UPDATE shop_credentials
            SET sign_count = ?, last_used_at = CURRENT_TIMESTAMP
            WHERE shop_account_id = ?
            """,
            (new_count, shop_account_id),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_shop_products(tier):
    if tier not in {"retail", "wholesale"}:
        raise ValueError("Choose a valid shop price tier.")
    conn = get_db_connection()
    rows = conn.execute(
        f"""
        SELECT p.id, p.product_id, p.product_name, p.unit, p.category,
               p.has_image, p.{tier} AS price
        FROM products p
        WHERE COALESCE(p.sellable, 1) = 1
          AND (p.supplier IS NULL OR TRIM(p.supplier) = ''
               OR p.supplier NOT IN (
                   SELECT supplier FROM supplier_state WHERE closed = 1
               ))
          AND p.{tier} > 0
        ORDER BY p.product_name COLLATE NOCASE, p.id
        """
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_shop_orders(shop_account_id):
    conn = get_db_connection()
    rows = conn.execute(
        """
        SELECT id, outlet_name, status, created_at, total_due
        FROM orders
        WHERE shop_account_id = ? AND source = 'shop-account'
        ORDER BY id DESC LIMIT 100
        """,
        (shop_account_id,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_shop_order(shop_account_id, order_id):
    conn = get_db_connection()
    order = conn.execute(
        """
        SELECT id, outlet_name, status, created_at, total_due
        FROM orders
        WHERE id = ? AND shop_account_id = ? AND source = 'shop-account'
        """,
        (order_id, shop_account_id),
    ).fetchone()
    if order is None:
        conn.close()
        return None, None
    items = conn.execute(
        """
        SELECT oi.product_id, oi.product_name, oi.quantity, p.unit,
               oi.selected_tier, oi.unit_price, oi.line_discount
        FROM order_items oi
        LEFT JOIN products p ON p.id = oi.product_pk
        WHERE oi.order_id = ?
        ORDER BY oi.id
        """,
        (order_id,),
    ).fetchall()
    conn.close()
    return dict(order), [dict(row) for row in items]


def merge_outlets(source_outlet_id, target_outlet_id, *, actor=""):
    if source_outlet_id == target_outlet_id:
        raise ValueError("Choose two different outlets to merge.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        source_row = conn.execute(
            "SELECT * FROM outlets WHERE id = ?", (source_outlet_id,)
        ).fetchone()
        target_row = conn.execute(
            "SELECT * FROM outlets WHERE id = ?", (target_outlet_id,)
        ).fetchone()
        if source_row is None or target_row is None:
            raise ValueError("Both outlets must exist before merging.")
        source = dict(source_row)
        target = dict(target_row)
        source_shop = conn.execute(
            "SELECT id FROM shop_accounts WHERE outlet_id = ?",
            (source_outlet_id,),
        ).fetchone()
        target_shop = conn.execute(
            "SELECT id FROM shop_accounts WHERE outlet_id = ?",
            (target_outlet_id,),
        ).fetchone()
        if source_shop and target_shop:
            raise ValueError(
                "Both outlets have shop accounts. Resolve the accounts before merging."
            )
        source_aliases = [
            row["alias"] for row in conn.execute(
                "SELECT alias FROM outlet_aliases WHERE outlet_id = ? ORDER BY id",
                (source_outlet_id,),
            ).fetchall()
        ]
        target_aliases = [
            row["alias"] for row in conn.execute(
                "SELECT alias FROM outlet_aliases WHERE outlet_id = ?",
                (target_outlet_id,),
            ).fetchall()
        ]

        other_labels = {
            _normalise_outlet_text(row["name"])
            for row in conn.execute(
                "SELECT name FROM outlets WHERE id NOT IN (?, ?)",
                (source_outlet_id, target_outlet_id),
            ).fetchall()
        }
        other_labels.update(
            _normalise_outlet_text(row["alias"])
            for row in conn.execute(
                """
                SELECT alias FROM outlet_aliases
                WHERE outlet_id NOT IN (?, ?)
                """,
                (source_outlet_id, target_outlet_id),
            ).fetchall()
        )
        all_merged_labels = [target["name"], *target_aliases, source["name"], *source_aliases]
        for label in all_merged_labels:
            if _normalise_outlet_text(label) in other_labels:
                raise ValueError(
                    f"Cannot merge because “{label}” is also assigned to another outlet."
                )

        target_alias_keys = {
            _normalise_outlet_text(alias) for alias in target_aliases
        }
        target_name_key = _normalise_outlet_text(target["name"])
        aliases_to_add = []
        for alias in [*source_aliases, source["name"]]:
            alias_key = _normalise_outlet_text(alias)
            if alias_key and alias_key != target_name_key and alias_key not in target_alias_keys:
                aliases_to_add.append(alias)
                target_alias_keys.add(alias_key)

        merged_profile = {
            "name": source["name"],
            "area": source["area"],
            "note": source["note"],
            "shop_type": source["shop_type"],
            "credit_limit": source["credit_limit"],
            "aliases": source_aliases,
        }
        conn.execute(
            """
            INSERT INTO outlet_merge_log
                (source_outlet_id, target_outlet_id, source_name,
                 source_profile_json, merged_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                source_outlet_id,
                target_outlet_id,
                source["name"],
                json.dumps(merged_profile, ensure_ascii=False),
                str(actor or "")[:120],
            ),
        )
        conn.execute(
            """
            UPDATE outlets
            SET area = ?, note = ?, shop_type = ?, credit_limit = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                target["area"] or source["area"],
                target["note"] or source["note"],
                target["shop_type"] or source["shop_type"],
                target["credit_limit"]
                if target["credit_limit"] is not None
                else source["credit_limit"],
                target_outlet_id,
            ),
        )
        if source_shop:
            conn.execute(
                """
                UPDATE shop_accounts
                SET outlet_id = ?, session_version = session_version + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (target_outlet_id, source_shop["id"]),
            )
        for alias in aliases_to_add:
            conn.execute(
                "INSERT INTO outlet_aliases (outlet_id, alias) VALUES (?, ?)",
                (target_outlet_id, alias),
            )
        orders_moved = conn.execute(
            """
            UPDATE orders
            SET outlet_id = ?, outlet_name = ?
            WHERE outlet_id = ?
            """,
            (target_outlet_id, target["name"], source_outlet_id),
        ).rowcount
        visits_moved = conn.execute(
            "UPDATE outlet_visits SET outlet_id = ? WHERE outlet_id = ?",
            (target_outlet_id, source_outlet_id),
        ).rowcount
        conn.execute(
            "UPDATE outlet_merge_log SET target_outlet_id = ? WHERE target_outlet_id = ?",
            (target_outlet_id, source_outlet_id),
        )
        conn.execute(
            """
            DELETE FROM outlet_duplicate_decisions
            WHERE outlet_a_id IN (?, ?) OR outlet_b_id IN (?, ?)
            """,
            (source_outlet_id, target_outlet_id, source_outlet_id, target_outlet_id),
        )
        conn.execute("DELETE FROM outlet_aliases WHERE outlet_id = ?", (source_outlet_id,))
        conn.execute("DELETE FROM outlets WHERE id = ?", (source_outlet_id,))
        conn.commit()
        return {
            "source_name": source["name"],
            "target_name": target["name"],
            "orders_moved": orders_moved,
            "visits_moved": visits_moved,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_area_directory():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT id, name FROM areas ORDER BY name COLLATE NOCASE"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_mobile_area_list():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT name FROM areas
            UNION
            SELECT DISTINCT TRIM(area) AS name FROM outlets
            WHERE TRIM(COALESCE(area, '')) != ''
            ORDER BY name COLLATE NOCASE
            """
        ).fetchall()
        return [row["name"] for row in rows if str(row["name"] or "").strip()]
    finally:
        conn.close()


def add_area(name):
    name = str(name or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Area name must be between 1 and 120 characters.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM areas WHERE name = ? COLLATE NOCASE", (name,)
        ).fetchone():
            conn.commit()
            return False
        conn.execute("INSERT INTO areas(name) VALUES (?)", (name,))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_area(area_id):
    conn = get_db_connection()
    try:
        cursor = conn.execute("DELETE FROM areas WHERE id = ?", (area_id,))
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def get_printer_profiles(user_key):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM printer_profiles WHERE user_key = ? "
            "ORDER BY device_key, is_default DESC, id",
            (user_key,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def add_printer_profile(
    user_key, device_key, name, connection, paper, width_mm=None, is_default=False
):
    user_key = str(user_key or "").strip()[:160]
    device_key = str(device_key or "").strip()
    name = str(name or "").strip()
    connection = str(connection or "").strip()
    paper = str(paper or "").strip()
    if not user_key or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", device_key):
        raise ValueError("A valid user and device are required.")
    if not name or len(name) > 80:
        raise ValueError("Printer name must be between 1 and 80 characters.")
    if connection not in {"bluetooth", "cable", "network"}:
        raise ValueError("Choose a supported printer connection.")
    if paper not in {"a4", "a5", "t58", "t80", "custom"}:
        raise ValueError("Choose a supported paper size.")
    if paper == "custom":
        try:
            width_mm = int(width_mm)
        except (TypeError, ValueError):
            raise ValueError("Custom paper width must be between 20 and 300 mm.") from None
        if not 20 <= width_mm <= 300:
            raise ValueError("Custom paper width must be between 20 and 300 mm.")
    elif paper == "t58":
        width_mm = 58
    elif paper == "t80":
        width_mm = 80
    else:
        width_mm = None

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM printer_profiles WHERE user_key = ? "
            "AND device_key = ? AND LOWER(name) = LOWER(?)",
            (user_key, device_key, name),
        ).fetchone():
            raise ValueError("That printer is already saved for this device.")
        has_printer = conn.execute(
            "SELECT 1 FROM printer_profiles WHERE user_key = ? AND device_key = ?",
            (user_key, device_key),
        ).fetchone()
        make_default = bool(is_default or not has_printer)
        if make_default:
            conn.execute(
                "UPDATE printer_profiles SET is_default = 0 "
                "WHERE user_key = ? AND device_key = ?",
                (user_key, device_key),
            )
        conn.execute(
            """
            INSERT INTO printer_profiles
                (user_key, device_key, name, connection, paper, width_mm, is_default)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_key, device_key, name, connection, paper, width_mm,
                int(make_default),
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_printer_default(user_key, profile_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        profile = conn.execute(
            "SELECT id, device_key FROM printer_profiles "
            "WHERE user_key = ? AND id = ?",
            (user_key, profile_id),
        ).fetchone()
        if profile is None:
            raise ValueError("Printer profile not found.")
        conn.execute(
            "UPDATE printer_profiles SET is_default = 0 "
            "WHERE user_key = ? AND device_key = ?",
            (user_key, profile["device_key"]),
        )
        conn.execute(
            "UPDATE printer_profiles SET is_default = 1 "
            "WHERE user_key = ? AND id = ?",
            (user_key, profile_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_printer_profile(user_key, profile_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        profile = conn.execute(
            "SELECT id, device_key, is_default FROM printer_profiles "
            "WHERE user_key = ? AND id = ?",
            (user_key, profile_id),
        ).fetchone()
        if profile is None:
            raise ValueError("Printer profile not found.")
        conn.execute(
            "DELETE FROM printer_profiles WHERE user_key = ? AND id = ?",
            (user_key, profile_id),
        )
        if profile["is_default"]:
            next_profile = conn.execute(
                "SELECT id FROM printer_profiles WHERE user_key = ? "
                "AND device_key = ? ORDER BY id LIMIT 1",
                (user_key, profile["device_key"]),
            ).fetchone()
            if next_profile:
                conn.execute(
                    "UPDATE printer_profiles SET is_default = 1 "
                    "WHERE user_key = ? AND id = ?",
                    (user_key, next_profile["id"]),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_outlet(name, area="", note="", shop_type=None, credit_limit=None):
    name = str(name or "").strip()
    area = str(area or "").strip()
    note = str(note or "").strip()
    if not name or len(name) > 200:
        raise ValueError("Outlet name is required and must be 200 characters or fewer.")
    if len(area) > 200 or len(note) > 500:
        raise ValueError("Outlet area or note is too long.")

    conn = get_db_connection()
    try:
        existing = conn.execute("SELECT id, name, area FROM outlets").fetchall()
        if any(
            _normalise_outlet_text(row["name"]) == _normalise_outlet_text(name)
            and _normalise_outlet_text(row["area"]) == _normalise_outlet_text(area)
            for row in existing
        ):
            raise ValueError("An outlet with that name and area already exists.")
        cursor = conn.execute(
            "INSERT INTO outlets (name, area, note, shop_type, credit_limit) VALUES (?, ?, ?, ?, ?)",
            (name, area, note, shop_type, credit_limit),
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def update_outlet(outlet_id, name, area="", note="", shop_type=None, credit_limit=None):
    name = str(name or "").strip()
    area = str(area or "").strip()
    note = str(note or "").strip()
    if not name or len(name) > 200:
        raise ValueError("Outlet name is required and must be 200 characters or fewer.")
    if len(area) > 200 or len(note) > 500:
        raise ValueError("Outlet area or note is too long.")

    conn = get_db_connection()
    try:
        existing = conn.execute(
            "SELECT id, name, area FROM outlets WHERE id != ?", (outlet_id,)
        ).fetchall()
        if any(
            _normalise_outlet_text(row["name"]) == _normalise_outlet_text(name)
            and _normalise_outlet_text(row["area"]) == _normalise_outlet_text(area)
            for row in existing
        ):
            raise ValueError("An outlet with that name and area already exists.")
        conn.execute("""
            UPDATE outlets
            SET name = ?, area = ?, note = ?, shop_type = ?, credit_limit = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (name, area, note, shop_type, credit_limit, outlet_id))
        if conn.total_changes == 0:
            raise ValueError("Outlet not found.")
        conn.execute(
            "UPDATE orders SET outlet_name = ? WHERE outlet_id = ?",
            (name, outlet_id),
        )
        conn.commit()
    finally:
        conn.close()


def add_outlet_alias(outlet_id, alias):
    alias = " ".join(str(alias or "").split())
    if not alias or len(alias) > 200:
        raise ValueError("Alias is required and must be 200 characters or fewer.")
    conn = get_db_connection()
    try:
        if conn.execute("SELECT 1 FROM outlets WHERE id = ?", (outlet_id,)).fetchone() is None:
            raise ValueError("Outlet not found.")
        existing = conn.execute(
            "SELECT alias FROM outlet_aliases WHERE outlet_id = ?", (outlet_id,)
        ).fetchall()
        if any(_normalise_outlet_text(row["alias"]) == _normalise_outlet_text(alias) for row in existing):
            raise ValueError("That alias is already registered for this outlet.")
        conn.execute("INSERT INTO outlet_aliases (outlet_id, alias) VALUES (?, ?)", (outlet_id, alias))
        conn.commit()
    finally:
        conn.close()


def delete_outlet_alias(outlet_id, alias_id):
    conn = get_db_connection()
    conn.execute(
        "DELETE FROM outlet_aliases WHERE id = ? AND outlet_id = ?",
        (alias_id, outlet_id),
    )
    conn.commit()
    conn.close()


def get_public_outlets():
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT id, name, area, note, shop_type
        FROM outlets ORDER BY name COLLATE NOCASE, area COLLATE NOCASE
    """).fetchall()
    aliases = conn.execute(
        "SELECT outlet_id, alias FROM outlet_aliases ORDER BY alias COLLATE NOCASE"
    ).fetchall()
    conn.close()
    aliases_by_outlet = {}
    for alias in aliases:
        aliases_by_outlet.setdefault(alias["outlet_id"], []).append(alias["alias"])
    result = [dict(row) for row in rows]
    for outlet in result:
        outlet["aliases"] = aliases_by_outlet.get(outlet["id"], [])
    return result


def create_mobile_order(
    rep_id, rep_name, client_order_id, snapshot_id, outlet_name, collected_at, items,
    outlet_id=None, visit_location=None, invoice_discount=0,
):
    """Create one authenticated mobile order using prices from a stored snapshot.

    Client order IDs are unique per rep so retries after an interrupted
    upload return the original order rather than creating a duplicate.
    """
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location = visit_location or {}
        visit_ignored_near_office = _location_is_near_office(conn, location)
        existing = conn.execute(
            """
            SELECT id, total_retail, total_wholesale, total_due, price_mismatch,
                   overstock
            FROM orders
            WHERE rep_id = ? AND client_order_id = ?
            """,
            (rep_id, client_order_id),
        ).fetchone()
        if existing:
            conn.commit()
            return {
                "order_id": existing["id"],
                "total_retail": existing["total_retail"],
                "total_wholesale": existing["total_wholesale"],
                "total_due": existing["total_due"],
                "price_mismatch": bool(existing["price_mismatch"]),
                "overstock": bool(existing["overstock"]),
                "visit_ignored_near_office": visit_ignored_near_office,
                "already_synced": True,
            }

        snapshot_row = conn.execute(
            "SELECT payload_json FROM catalog_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if snapshot_row is None:
            raise ValueError("Catalog snapshot is no longer available. Sync the catalog and retry.")

        snapshot_products = json.loads(snapshot_row["payload_json"])
        snapshot_by_pk = {int(product["id"]): product for product in snapshot_products}
        if not isinstance(items, list) or not items:
            raise ValueError("Order must contain at least one item.")

        line_items = []
        total_retail = 0.0
        total_wholesale = 0.0
        selected_subtotal = 0.0
        line_discount_total = 0.0
        price_mismatch = False
        quantities = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Invalid order item.")
            pk = item.get("product_pk")
            quantity = item.get("quantity")
            if isinstance(pk, bool) or isinstance(quantity, bool):
                raise ValueError("Invalid product or quantity.")
            try:
                pk = int(pk)
                quantity = int(quantity)
            except (TypeError, ValueError):
                raise ValueError("Invalid product or quantity.") from None
            if quantity < 1 or quantity > 999:
                raise ValueError("Order quantities must be between 1 and 999.")
            if pk not in snapshot_by_pk:
                raise ValueError("An ordered product is not in the selected catalog snapshot.")
            tier = str(item.get("tier", "retail") or "retail").strip().lower()
            if tier not in {"retail", "wholesale"}:
                raise ValueError("Choose a valid price tier.")
            try:
                discount = round(float(item.get("discount", 0) or 0), 2)
            except (TypeError, ValueError):
                raise ValueError("Line discounts must be valid amounts.") from None
            if not math.isfinite(discount) or discount < 0:
                raise ValueError("Line discounts must be non-negative amounts.")
            quantities.append((pk, tier, discount, quantity))

        overstock = _offline_order_overstock(
            conn,
            [
                {"product_pk": pk, "quantity": quantity}
                for pk, _tier, _discount, quantity in quantities
            ],
        )
        for pk, tier, discount, quantity in quantities:
            saved_product = snapshot_by_pk[pk]
            current = conn.execute(
                "SELECT product_id, product_name, retail, wholesale, status, generation, actual_base, base_price FROM products WHERE id = ?",
                (pk,),
            ).fetchone()
            if (
                current is None
                or current["product_id"] != saved_product["product_id"]
                or current["generation"] != saved_product["generation"]
                or current["retail"] != saved_product["retail"]
                or current["wholesale"] != saved_product["wholesale"]
                or current["status"] != saved_product["status"]
            ):
                price_mismatch = True

            unit_retail = float(saved_product["retail"] or 0)
            unit_wholesale = float(saved_product["wholesale"] or 0)
            line_retail = unit_retail * quantity
            line_wholesale = unit_wholesale * quantity
            unit_price = unit_retail if tier == "retail" else unit_wholesale
            line_subtotal = unit_price * quantity
            if discount > line_subtotal:
                raise ValueError("A line discount cannot exceed its line total.")
            line_items.append({
                "product_pk": pk,
                "product_generation": saved_product["generation"],
                "product_id": saved_product["product_id"],
                "product_name": saved_product["product_name"],
                "unit_retail": unit_retail,
                "unit_wholesale": unit_wholesale,
                "quantity": quantity,
                "line_retail": line_retail,
                "line_wholesale": line_wholesale,
                "selected_tier": tier,
                "unit_price": unit_price,
                "line_discount": discount,
                "actual_base_snapshot": (
                    current["actual_base"] if current is not None else None
                ),
                "base_price_snapshot": (
                    current["base_price"] if current is not None else None
                ),
            })
            total_retail += line_retail
            total_wholesale += line_wholesale
            selected_subtotal += line_subtotal
            line_discount_total += discount

        try:
            invoice_discount = round(float(invoice_discount or 0), 2)
        except (TypeError, ValueError):
            raise ValueError("Invoice discount must be a valid amount.") from None
        if (
            not math.isfinite(invoice_discount)
            or invoice_discount < 0
            or invoice_discount > selected_subtotal - line_discount_total
        ):
            raise ValueError("Invoice discount must not exceed the remaining order total.")
        total_due = round(
            selected_subtotal - line_discount_total - invoice_discount, 2
        )

        if outlet_id is not None:
            selected_outlet = conn.execute(
                "SELECT id, name FROM outlets WHERE id = ?", (outlet_id,)
            ).fetchone()
            if selected_outlet is None:
                raise ValueError("Selected outlet is no longer available. Refresh the outlet list and retry.")
        else:
            outlet_id = _resolve_outlet_id(conn, outlet_name)
            selected_outlet = (
                conn.execute("SELECT id, name FROM outlets WHERE id = ?", (outlet_id,)).fetchone()
                if outlet_id is not None else None
            )
        if selected_outlet is not None:
            outlet_name = selected_outlet["name"]
        conn.execute(
            """
            INSERT INTO orders
                (rep_id, rep_name, outlet_id, outlet_name, total_retail, total_wholesale,
                 invoice_discount, total_due, client_order_id, catalog_snapshot_id,
                 price_mismatch, overstock, created_at,
                 sync_received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                rep_id, rep_name, outlet_id, outlet_name, total_retail, total_wholesale,
                invoice_discount, total_due, client_order_id, snapshot_id,
                int(price_mismatch), int(overstock), collected_at,
            ),
        )
        order_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        if outlet_id is not None:
            if not visit_ignored_near_office:
                conn.execute(
                    """
                    INSERT INTO outlet_visits
                        (outlet_id, rep_id, rep_name, visit_type, visited_at, order_id,
                         latitude, longitude, accuracy)
                    VALUES (?, ?, ?, 'order', ?, ?, ?, ?, ?)
                    """,
                    (
                        outlet_id,
                        rep_id,
                        rep_name,
                        collected_at,
                        order_id,
                        location.get("latitude"),
                        location.get("longitude"),
                        location.get("accuracy"),
                    ),
                )
            if (
                location
                and not visit_ignored_near_office
                and (location.get("accuracy") is None or location["accuracy"] <= 60)
            ):
                conn.execute(
                    """
                    UPDATE outlets SET lat = ?, lng = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND (lat IS NULL OR lng IS NULL)
                    """,
                    (location["latitude"], location["longitude"], outlet_id),
                )
        for item in line_items:
            conn.execute(
                """
                INSERT INTO order_items
                    (order_id, product_pk, product_generation, product_id, product_name,
                     unit_retail, unit_wholesale, quantity, line_retail, line_wholesale,
                     selected_tier, unit_price, line_discount, actual_base_snapshot,
                     base_price_snapshot)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id, item["product_pk"], item["product_generation"],
                    item["product_id"], item["product_name"],
                    item["unit_retail"], item["unit_wholesale"], item["quantity"],
                    item["line_retail"], item["line_wholesale"],
                    item["selected_tier"], item["unit_price"], item["line_discount"],
                    item["actual_base_snapshot"],
                    item["base_price_snapshot"],
                ),
            )
        conn.commit()
        return {
            "order_id": order_id,
            "total_retail": total_retail,
            "total_wholesale": total_wholesale,
            "total_due": total_due,
            "price_mismatch": price_mismatch,
            "overstock": overstock,
            "visit_ignored_near_office": visit_ignored_near_office,
            "already_synced": False,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_mobile_visit(
    rep_id,
    rep_name,
    client_visit_id,
    outlet_name,
    visited_at,
    *,
    visit_type="general",
    note="",
    outlet_id=None,
    visit_location=None,
):
    """Create one retry-safe standalone visit from an authenticated field rep."""
    outlet_name = " ".join(str(outlet_name or "").split())
    visit_type = " ".join(str(visit_type or "").split())
    note = str(note or "").strip()
    if not outlet_name or len(outlet_name) > 200:
        raise ValueError("Outlet name is required and must be 200 characters or fewer.")
    if not visit_type or len(visit_type) > 40:
        raise ValueError("Visit type is required and must be 40 characters or fewer.")
    if len(note) > 500:
        raise ValueError("Visit note must be 500 characters or fewer.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT id FROM outlet_visits
            WHERE rep_id = ? AND client_visit_id = ?
            """,
            (rep_id, client_visit_id),
        ).fetchone()
        if existing:
            conn.commit()
            return {"visit_id": existing["id"], "already_synced": True}

        location = visit_location or {}
        if _location_is_near_office(conn, location):
            conn.commit()
            return {
                "visit_id": None,
                "already_synced": False,
                "ignored_near_office": True,
            }

        normalized_name = _normalise_outlet_text(outlet_name)
        if outlet_id is not None:
            selected = conn.execute(
                "SELECT id, name FROM outlets WHERE id = ?", (outlet_id,)
            ).fetchone()
            if selected is None:
                raise ValueError("Selected outlet is no longer available. Refresh the outlet list and retry.")
            aliases = conn.execute(
                "SELECT alias FROM outlet_aliases WHERE outlet_id = ?",
                (outlet_id,),
            ).fetchall()
            if normalized_name not in {
                _normalise_outlet_text(selected["name"]),
                *(_normalise_outlet_text(alias["alias"]) for alias in aliases),
            }:
                raise ValueError("Selected outlet does not match the recorded outlet name.")
            outlet_id = selected["id"]
            outlet_name = selected["name"]
        else:
            matching_ids = {
                row["id"]
                for row in conn.execute("SELECT id, name FROM outlets").fetchall()
                if _normalise_outlet_text(row["name"]) == normalized_name
            }
            matching_ids.update(
                row["outlet_id"]
                for row in conn.execute("SELECT outlet_id, alias FROM outlet_aliases").fetchall()
                if _normalise_outlet_text(row["alias"]) == normalized_name
            )
            if len(matching_ids) > 1:
                raise ValueError("This outlet name matches multiple outlets. Choose the correct outlet and retry.")
            if matching_ids:
                outlet_id = matching_ids.pop()
                outlet_name = conn.execute(
                    "SELECT name FROM outlets WHERE id = ?", (outlet_id,)
                ).fetchone()["name"]
            else:
                outlet_id = conn.execute(
                    "INSERT INTO outlets (name) VALUES (?)", (outlet_name,)
                ).lastrowid

        cursor = conn.execute(
            """
            INSERT INTO outlet_visits
                (outlet_id, rep_id, rep_name, visit_type, visited_at,
                 client_visit_id, note, latitude, longitude, accuracy)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                outlet_id,
                rep_id,
                rep_name,
                visit_type,
                visited_at,
                client_visit_id,
                note,
                location.get("latitude"),
                location.get("longitude"),
                location.get("accuracy"),
            ),
        )
        if (
            location
            and (location.get("accuracy") is None or location["accuracy"] <= 60)
        ):
            conn.execute(
                """
                UPDATE outlets SET lat = ?, lng = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND (lat IS NULL OR lng IS NULL)
                """,
                (location["latitude"], location["longitude"], outlet_id),
            )
        conn.commit()
        return {"visit_id": cursor.lastrowid, "already_synced": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_delivery_board():
    conn = get_db_connection()
    try:
        orders = conn.execute("""
            SELECT o.id, o.rep_name, o.outlet_name, o.total_retail, o.created_at,
                   o.delivery_rep_id, outlet.area,
                   assigned.code AS delivery_code,
                   assigned.name AS delivery_name,
                   da.stock_location_id, locations.name AS stock_location_name
            FROM orders o
            LEFT JOIN outlets outlet ON outlet.id = o.outlet_id
            LEFT JOIN sales_reps assigned ON assigned.id = o.delivery_rep_id
            LEFT JOIN delivery_assignments da
              ON da.order_id = o.id AND da.active = 1
            LEFT JOIN stock_locations locations ON locations.id = da.stock_location_id
            WHERE o.status = 'New'
            ORDER BY o.created_at, o.id
        """).fetchall()
        reps = conn.execute("""
            SELECT id, code, name FROM sales_reps
            WHERE active = 1 AND mobile_username IS NOT NULL
              AND mobile_username != '' AND mobile_password_hash IS NOT NULL
            ORDER BY name COLLATE NOCASE
        """).fetchall()
        return [dict(row) for row in orders], [dict(row) for row in reps]
    finally:
        conn.close()


def assign_delivery_order(order_id, rep_id, *, actor="", location_id=1):
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Assignment actor is too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT id, status FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise ValueError("Order not found.")
        if order["status"] != "New":
            raise ValueError("Only new orders can be assigned for delivery.")
        location_id = _validated_stock_location_id(conn, location_id)
        rep = conn.execute("""
            SELECT id FROM sales_reps
            WHERE id = ? AND active = 1 AND mobile_username IS NOT NULL
              AND mobile_username != '' AND mobile_password_hash IS NOT NULL
        """, (rep_id,)).fetchone()
        if rep is None:
            raise ValueError("Choose an active rep with mobile sign-in configured.")
        conn.execute(
            "UPDATE delivery_assignments SET active = 0 WHERE order_id = ? AND active = 1",
            (order_id,),
        )
        conn.execute("""
            INSERT INTO delivery_assignments
                (order_id, rep_id, stock_location_id, assigned_by)
            VALUES (?, ?, ?, ?)
        """, (order_id, rep_id, location_id, actor))
        conn.execute(
            "UPDATE orders SET delivery_rep_id = ? WHERE id = ?",
            (rep_id, order_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_mobile_loadout(
    rep_id,
    client_loadout_id,
    load_date,
    area,
    items,
):
    load_date = str(load_date or "").strip()
    area = " ".join(str(area or "").split())
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", load_date):
        raise ValueError("Load date must use YYYY-MM-DD format.")
    try:
        if date.fromisoformat(load_date).isoformat() != load_date:
            raise ValueError
    except ValueError:
        raise ValueError("Load date must be a real calendar date.") from None
    if not area or len(area) > 200:
        raise ValueError("Area is required and must be 200 characters or fewer.")
    if not isinstance(items, (list, tuple)) or not items or len(items) > 100:
        raise ValueError("Add between 1 and 100 products to the load-out.")

    try:
        parsed_uuid = uuid.UUID(str(client_loadout_id))
        if str(parsed_uuid) != str(client_loadout_id).lower():
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Load-out ID must be a UUID.") from None
    client_loadout_id = str(parsed_uuid)

    quantities_by_product = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each load-out item must contain a product and quantity.")
        try:
            product_pk = int(item.get("product_pk"))
        except (TypeError, ValueError):
            raise ValueError("Choose a valid product for every load-out item.") from None
        quantity = _validated_stock_number(
            item.get("quantity"), field_name="Load-out quantity", allow_zero=False
        )
        quantities_by_product[product_pk] = (
            quantities_by_product.get(product_pk, 0.0) + quantity
        )

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rep = conn.execute(
            "SELECT id, active FROM sales_reps WHERE id = ?", (rep_id,)
        ).fetchone()
        if rep is None or not rep["active"]:
            raise ValueError("Sales representative is not active.")
        existing = conn.execute(
            """
            SELECT id FROM mobile_loadouts
            WHERE seller_id = ? AND client_loadout_id = ?
            """,
            (rep_id, client_loadout_id),
        ).fetchone()
        if existing:
            conn.commit()
            return {"loadout_id": existing["id"], "already_exists": True}

        products = []
        for product_pk, quantity in sorted(quantities_by_product.items()):
            product = conn.execute(
                """
                SELECT id, product_id, product_name, unit, generation,
                       sellable, pool_id, pack_factor
                FROM products WHERE id = ?
                """,
                (product_pk,),
            ).fetchone()
            if product is None or not product["sellable"]:
                raise ValueError("A load-out product is inactive or not sellable.")
            factor = _stock_unit_factor(conn, product_pk)
            if factor > 1 and abs(quantity - round(quantity)) > 1e-9:
                raise ValueError("Pack load-out quantities must be whole packs.")
            products.append((dict(product), quantity))

        cursor = conn.execute(
            """
            INSERT INTO mobile_loadouts
                (seller_id, client_loadout_id, load_date, area, status)
            VALUES (?, ?, ?, ?, 'listed')
            """,
            (rep_id, client_loadout_id, load_date, area),
        )
        loadout_id = cursor.lastrowid
        if loadout_id is None:
            raise RuntimeError("The mobile load-out was not created.")
        for product, quantity in products:
            conn.execute(
                """
                INSERT INTO mobile_loadout_items
                    (loadout_id, product_pk, product_generation, product_id,
                     product_name, unit, quantity)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    loadout_id,
                    product["id"],
                    product["generation"] or 1,
                    product["product_id"] or "",
                    product["product_name"] or "",
                    product["unit"] or "",
                    quantity,
                ),
            )
        conn.commit()
        return {"loadout_id": loadout_id, "already_exists": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_mobile_loadouts(*, rep_id=None, load_date=None, limit=200):
    limit = max(1, min(int(limit), 500))
    conn = get_db_connection()
    try:
        conditions = []
        params = []
        if rep_id is not None:
            conditions.append("l.seller_id = ?")
            params.append(rep_id)
        if load_date is not None:
            conditions.append("l.load_date = ?")
            params.append(load_date)
        where_clause = (
            "WHERE " + " AND ".join(conditions) if conditions else ""
        )
        rows = conn.execute(
            f"""
            SELECT l.*, r.code AS seller_code, r.name AS seller_name
            FROM mobile_loadouts l
            JOIN sales_reps r ON r.id = l.seller_id
            {where_clause}
            ORDER BY l.load_date DESC, l.id DESC
            LIMIT ?
            """,
            (*params, limit),
        ).fetchall()
        loadouts = []
        for row in rows:
            items = conn.execute(
                """
                SELECT product_pk, product_generation, product_id,
                       product_name, unit, quantity
                FROM mobile_loadout_items
                WHERE loadout_id = ?
                ORDER BY product_id
                """,
                (row["id"],),
            ).fetchall()
            loadouts.append({
                **dict(row),
                "items": [dict(item) for item in items],
            })
        return loadouts
    finally:
        conn.close()


def mark_mobile_loadout_taken(loadout_id, rep_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        loadout = conn.execute(
            "SELECT * FROM mobile_loadouts WHERE id = ?", (loadout_id,)
        ).fetchone()
        if loadout is None:
            raise LookupError("Mobile load-out not found.")
        if loadout["seller_id"] != rep_id:
            raise PermissionError("This load-out belongs to another seller.")
        if loadout["status"] == "taken":
            conn.commit()
            return dict(loadout)
        conn.execute(
            """
            UPDATE mobile_loadouts
            SET status = 'taken', taken_at = CURRENT_TIMESTAMP
            WHERE id = ? AND seller_id = ? AND status = 'listed'
            """,
            (loadout_id, rep_id),
        )
        updated = conn.execute(
            "SELECT * FROM mobile_loadouts WHERE id = ?", (loadout_id,)
        ).fetchone()
        conn.commit()
        return dict(updated)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_mobile_loadout(loadout_id, rep_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        loadout = conn.execute(
            "SELECT * FROM mobile_loadouts WHERE id = ?", (loadout_id,)
        ).fetchone()
        if loadout is None:
            raise LookupError("Mobile load-out not found.")
        if loadout["seller_id"] != rep_id:
            raise PermissionError("This load-out belongs to another seller.")
        if loadout["status"] != "listed":
            raise ValueError("A taken load-out cannot be deleted.")
        conn.execute("DELETE FROM mobile_loadouts WHERE id = ?", (loadout_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_mobile_pending_voucher(
    rep_id,
    client_voucher_id,
    snapshot_id,
    outlet_name,
    area,
    redeliver_date,
    items,
    *,
    outlet_id=None,
):
    try:
        parsed_id = uuid.UUID(str(client_voucher_id))
        if str(parsed_id) != str(client_voucher_id).lower():
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Pending voucher ID must be a UUID.") from None
    client_voucher_id = str(parsed_id)
    if not isinstance(snapshot_id, str) or not re.fullmatch(r"[a-f0-9]{64}", snapshot_id):
        raise ValueError("Invalid catalog snapshot.")
    if not isinstance(items, list) or not items or len(items) > 200:
        raise ValueError("Pending voucher must contain at least one product.")
    if not isinstance(redeliver_date, str):
        raise ValueError("Re-delivery date must use YYYY-MM-DD format.")
    try:
        parsed_date = date.fromisoformat(redeliver_date)
    except ValueError:
        raise ValueError("Re-delivery date must use YYYY-MM-DD format.") from None
    if parsed_date.isoformat() != redeliver_date:
        raise ValueError("Re-delivery date must use YYYY-MM-DD format.")
    outlet_name = str(outlet_name or "").strip()
    area = str(area or "").strip()
    try:
        rep_id = int(rep_id)
        if outlet_id is not None:
            outlet_id = int(outlet_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid seller and outlet.") from None
    if outlet_id is None:
        if not outlet_name or len(outlet_name) > 200:
            raise ValueError("Outlet name is required and must be 200 characters or fewer.")
        if not area or len(area) > 120:
            raise ValueError("Area is required and must be 120 characters or fewer.")
    elif len(outlet_name) > 200 or len(area) > 120:
        raise ValueError("Outlet details are too long.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT id, status, order_id, mobile_order_id
            FROM mobile_pending_vouchers
            WHERE seller_id = ? AND client_voucher_id = ?
            """,
            (rep_id, client_voucher_id),
        ).fetchone()
        if existing:
            conn.commit()
            return {
                "pending_voucher_id": existing["id"],
                "mobile_order_id": existing["mobile_order_id"],
                "status": existing["status"],
                "order_id": existing["order_id"],
                "already_exists": True,
            }
        seller = conn.execute(
            "SELECT id FROM sales_reps WHERE id = ? AND active = 1", (rep_id,)
        ).fetchone()
        if seller is None:
            raise ValueError("Seller is not active.")
        snapshot_row = conn.execute(
            "SELECT payload_json FROM catalog_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if snapshot_row is None:
            raise ValueError("Catalog snapshot is no longer available. Sync the catalog and retry.")
        try:
            snapshot = json.loads(snapshot_row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            raise ValueError("Catalog snapshot is invalid.") from None
        snapshot_by_pk = {
            int(product["id"]): product for product in snapshot
            if isinstance(product, dict) and str(product.get("id", "")).isdigit()
        }

        outlet = None
        if outlet_id is not None:
            outlet = conn.execute(
                "SELECT id, name, area FROM outlets WHERE id = ?", (outlet_id,)
            ).fetchone()
            if outlet is None:
                raise ValueError("Selected outlet is no longer available.")
            outlet_name = outlet["name"]
            area = (outlet["area"] or "").strip() or area
        if not area or len(area) > 120:
            raise ValueError("Area is required and must be 120 characters or fewer.")

        parsed_items = []
        seen_products = set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Invalid pending-voucher item.")
            raw_product_pk = item.get("product_pk")
            raw_quantity = item.get("quantity")
            if isinstance(raw_product_pk, bool) or isinstance(raw_quantity, bool):
                raise ValueError("Invalid product or quantity.")
            try:
                product_pk = int(raw_product_pk)
                quantity = int(raw_quantity)
            except (TypeError, ValueError):
                raise ValueError("Invalid product or quantity.") from None
            if product_pk < 1 or quantity < 1 or quantity > 999:
                raise ValueError("Quantities must be between 1 and 999.")
            if product_pk in seen_products:
                raise ValueError("Each product may appear only once.")
            seen_products.add(product_pk)
            tier = str(item.get("tier", "retail") or "retail").strip().lower()
            if tier not in {"retail", "wholesale"}:
                raise ValueError("Choose a valid price tier.")
            saved = snapshot_by_pk.get(product_pk)
            if saved is None:
                raise ValueError("An ordered product is not in the selected catalog snapshot.")
            product = conn.execute(
                """
                SELECT id, product_id, product_name, unit, generation,
                       retail, wholesale, sellable
                FROM products WHERE id = ?
                """,
                (product_pk,),
            ).fetchone()
            if product is None or not product["sellable"]:
                raise ValueError("A pending-voucher product is inactive or not sellable.")
            if (
                product["product_id"] != saved.get("product_id")
                or product["generation"] != saved.get("generation")
            ):
                raise ValueError("A pending-voucher product changed. Sync the catalog and retry.")
            price = float(saved.get(tier) or 0)
            if not math.isfinite(price) or price <= 0:
                raise ValueError(
                    f"{product['product_id']} has no {tier} selling price."
                )
            parsed_items.append((product, quantity, tier, price))

        mobile_order = conn.execute(
            """
            SELECT id FROM mobile_pending_orders
            WHERE seller_id = ? AND area = ? AND status = 'open'
            """,
            (rep_id, area),
        ).fetchone()
        if mobile_order is None:
            cursor = conn.execute(
                """
                INSERT INTO mobile_pending_orders (seller_id, area)
                VALUES (?, ?)
                """,
                (rep_id, area),
            )
            mobile_order_id = cursor.lastrowid
            if mobile_order_id is None:
                raise RuntimeError("The mobile order was created without an identifier.")
        else:
            mobile_order_id = mobile_order["id"]

        cursor = conn.execute(
            """
            INSERT INTO mobile_pending_vouchers
                (seller_id, mobile_order_id, client_voucher_id,
                 catalog_snapshot_id, outlet_id,
                 outlet_name, area, redeliver_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rep_id, mobile_order_id, client_voucher_id, snapshot_id, outlet_id,
                outlet_name, area, redeliver_date,
            ),
        )
        pending_voucher_id = cursor.lastrowid
        if pending_voucher_id is None:
            raise RuntimeError("The pending voucher was created without an identifier.")
        for product, quantity, tier, price in parsed_items:
            conn.execute(
                """
                INSERT INTO mobile_pending_voucher_items
                    (pending_voucher_id, product_pk, product_generation,
                     product_id, product_name, unit, quantity, tier, unit_price)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pending_voucher_id, product["id"], product["generation"],
                    product["product_id"], product["product_name"], product["unit"] or "",
                    quantity, tier, price,
                ),
            )
        conn.commit()
        return {
            "pending_voucher_id": pending_voucher_id,
            "mobile_order_id": mobile_order_id,
            "status": "pending",
            "order_id": None,
            "already_exists": False,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_mobile_pending_vouchers(
    *, rep_id=None, redeliver_date=None, mobile_order_id=None, limit=200
):
    limit = max(1, min(int(limit), 500))
    conn = get_db_connection()
    try:
        conditions = []
        params = []
        if rep_id is not None:
            conditions.append("v.seller_id = ?")
            params.append(rep_id)
        if redeliver_date is not None:
            conditions.append("v.redeliver_date = ?")
            params.append(redeliver_date)
        if mobile_order_id is not None:
            conditions.append("v.mobile_order_id = ?")
            params.append(mobile_order_id)
        where_clause = (
            "WHERE " + " AND ".join(conditions) if conditions else ""
        )
        rows = conn.execute(
            f"""
            SELECT v.*, r.code AS seller_code, r.name AS seller_name,
                   mo.status AS mobile_order_status
            FROM mobile_pending_vouchers v
            JOIN sales_reps r ON r.id = v.seller_id
            LEFT JOIN mobile_pending_orders mo ON mo.id = v.mobile_order_id
            {where_clause}
            ORDER BY v.created_at DESC, v.id DESC
            LIMIT ?
            """,
            (*params, limit),
        ).fetchall()
        vouchers = []
        for row in rows:
            items = conn.execute(
                """
                SELECT product_pk, product_generation, product_id, product_name,
                       unit, quantity, tier, unit_price
                FROM mobile_pending_voucher_items
                WHERE pending_voucher_id = ?
                ORDER BY id
                """,
                (row["id"],),
            ).fetchall()
            item_rows = [dict(item) for item in items]
            total = sum(
                item["quantity"] * item["unit_price"] for item in item_rows
            )
            vouchers.append({
                **dict(row),
                "items": item_rows,
                "total": round(total, 2),
            })
        return vouchers
    finally:
        conn.close()


def get_messenger_config():
    keys = {
        "page_id": "messenger_page_id",
        "page_token": "messenger_page_token",
        "app_secret": "messenger_app_secret",
        "verify_token": "messenger_verify_token",
    }
    conn = get_db_connection()
    try:
        rows = {
            row["setting_key"]: row["setting_value"]
            for row in conn.execute(
                """
                SELECT setting_key, setting_value FROM business_settings
                WHERE setting_key IN (?, ?, ?, ?)
                """,
                tuple(keys.values()),
            ).fetchall()
        }
        return {name: rows.get(key, "") for name, key in keys.items()}
    finally:
        conn.close()


def save_messenger_config(values, *, actor=""):
    keys = {
        "page_id": "messenger_page_id",
        "page_token": "messenger_page_token",
        "app_secret": "messenger_app_secret",
        "verify_token": "messenger_verify_token",
    }
    if not isinstance(values, dict):
        raise ValueError("Messenger settings must be a mapping.")
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Settings editor name is too long.")
    normalized = {}
    for field in keys:
        value = str(values.get(field, "") or "").strip()
        if len(value) > 4096:
            raise ValueError("A Messenger setting exceeds the allowed length.")
        if value:
            normalized[keys[field]] = value
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for key, value in normalized.items():
            conn.execute(
                """
                INSERT INTO business_settings
                    (setting_key, setting_value, updated_by, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(setting_key) DO UPDATE SET
                    setting_value = excluded.setting_value,
                    updated_by = excluded.updated_by,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, value, actor),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def issue_messenger_link_code(outlet_id, *, actor=""):
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Code issuer name is too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            outlet_id = int(outlet_id)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid outlet.") from None
        outlet = conn.execute(
            "SELECT id, name FROM outlets WHERE id = ?", (outlet_id,)
        ).fetchone()
        if outlet is None:
            raise ValueError("Outlet not found.")
        if conn.execute(
            "SELECT 1 FROM messenger_shop_links WHERE outlet_id = ?",
            (outlet_id,),
        ).fetchone():
            raise ValueError("This outlet is already linked to Messenger.")
        conn.execute(
            """
            UPDATE messenger_link_codes
            SET expires_at = CURRENT_TIMESTAMP
            WHERE outlet_id = ? AND used_at IS NULL
            """,
            (outlet_id,),
        )
        expires_at = (
            datetime.now(timezone.utc) + timedelta(days=7)
        ).strftime("%Y-%m-%d %H:%M:%S")
        for _attempt in range(10):
            code = f"{secrets.randbelow(1_000_000):06d}"
            try:
                conn.execute(
                    """
                    INSERT INTO messenger_link_codes
                        (outlet_id, code, expires_at, created_by)
                    VALUES (?, ?, ?, ?)
                    """,
                    (outlet_id, code, expires_at, actor),
                )
                conn.commit()
                return {"code": code, "outlet_name": outlet["name"], "expires_at": expires_at}
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("Could not issue a unique Messenger link code.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def link_messenger_outlet(code, chat_user_id):
    code = str(code or "").strip()
    chat_user_id = str(chat_user_id or "").strip()
    if not re.fullmatch(r"\d{6}", code) or not re.fullmatch(r"\d{5,40}", chat_user_id):
        return "invalid", None
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM messenger_shop_links WHERE chat_user_id = ?",
            (chat_user_id,),
        ).fetchone():
            conn.commit()
            return "already", None
        row = conn.execute(
            """
            SELECT c.id, c.outlet_id, o.name
            FROM messenger_link_codes c
            JOIN outlets o ON o.id = c.outlet_id
            WHERE c.code = ? AND c.used_at IS NULL
              AND c.expires_at > CURRENT_TIMESTAMP
            """,
            (code,),
        ).fetchone()
        if row is None:
            conn.commit()
            return "invalid", None
        if conn.execute(
            "SELECT 1 FROM messenger_shop_links WHERE outlet_id = ?",
            (row["outlet_id"],),
        ).fetchone():
            conn.commit()
            return "taken", None
        conn.execute(
            """
            INSERT INTO messenger_shop_links (outlet_id, chat_user_id)
            VALUES (?, ?)
            """,
            (row["outlet_id"], chat_user_id),
        )
        conn.execute(
            """
            UPDATE messenger_link_codes
            SET used_at = CURRENT_TIMESTAMP, used_by = ?
            WHERE id = ? AND used_at IS NULL
            """,
            (chat_user_id, row["id"]),
        )
        conn.execute(
            "DELETE FROM messenger_chat_sessions WHERE chat_user_id = ?",
            (chat_user_id,),
        )
        conn.commit()
        return "linked", {"outlet_id": row["outlet_id"], "outlet_name": row["name"]}
    except sqlite3.IntegrityError:
        conn.rollback()
        return "taken", None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_messenger_link(chat_user_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT l.*, o.name AS outlet_name, o.area, o.shop_type
            FROM messenger_shop_links l
            JOIN outlets o ON o.id = l.outlet_id
            WHERE l.chat_user_id = ?
            """,
            (str(chat_user_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_messenger_subscription(chat_user_id, subscribed):
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE messenger_shop_links
            SET subscribed = ?
            WHERE chat_user_id = ?
            """,
            (1 if subscribed else 0, str(chat_user_id)),
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def get_messenger_links():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT l.*, o.name AS outlet_name, o.area, o.shop_type
            FROM messenger_shop_links l
            JOIN outlets o ON o.id = l.outlet_id
            ORDER BY o.name COLLATE NOCASE, o.area COLLATE NOCASE
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def unlink_messenger_outlet(outlet_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT chat_user_id FROM messenger_shop_links WHERE outlet_id = ?",
            (outlet_id,),
        ).fetchone()
        if row is None:
            conn.commit()
            return False
        conn.execute(
            "DELETE FROM messenger_chat_sessions WHERE chat_user_id = ?",
            (row["chat_user_id"],),
        )
        conn.execute(
            "DELETE FROM messenger_shop_links WHERE outlet_id = ?",
            (outlet_id,),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def claim_messenger_event(event_id):
    event_id = str(event_id or "").strip()
    if not event_id or len(event_id) > 255:
        return False
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO messenger_event_log (event_id) VALUES (?)",
            (event_id,),
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def get_messenger_chat_session(chat_user_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT s.*, o.name AS outlet_name, o.shop_type
            FROM messenger_chat_sessions s
            JOIN outlets o ON o.id = s.outlet_id
            WHERE s.chat_user_id = ?
              AND s.updated_at >= datetime('now', '-7 days')
            """,
            (str(chat_user_id),),
        ).fetchone()
        if row is None:
            return None
        try:
            cart = json.loads(row["cart_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            raise ValueError("Messenger cart data is invalid.") from None
        if not isinstance(cart, list):
            raise ValueError("Messenger cart data is invalid.")
        return {**dict(row), "cart": cart}
    finally:
        conn.close()


def save_messenger_chat_session(chat_user_id, outlet_id, cart, idempotency_key=""):
    if not isinstance(cart, list) or len(cart) > 100:
        raise ValueError("Messenger cart is invalid.")
    cart_json = json.dumps(cart, ensure_ascii=False, separators=(",", ":"))
    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO messenger_chat_sessions
                (chat_user_id, outlet_id, cart_json, idempotency_key, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(chat_user_id) DO UPDATE SET
                outlet_id = excluded.outlet_id,
                cart_json = excluded.cart_json,
                idempotency_key = excluded.idempotency_key,
                updated_at = CURRENT_TIMESTAMP
            """,
            (str(chat_user_id), outlet_id, cart_json, str(idempotency_key or "")),
        )
        conn.commit()
    finally:
        conn.close()


def get_messenger_products(search, outlet_id, limit=5):
    search = str(search or "").strip()
    if len(search) < 2:
        return []
    limit = max(1, min(int(limit), 10))
    conn = get_db_connection()
    try:
        outlet = conn.execute(
            "SELECT shop_type FROM outlets WHERE id = ?", (outlet_id,)
        ).fetchone()
        if outlet is None:
            return []
        tier = shop_price_tier(outlet["shop_type"]) or "retail"
        rows = conn.execute(
            f"""
            SELECT p.id, p.product_id, p.product_name, p.unit, p.{tier} AS price
            FROM products p
            WHERE COALESCE(p.sellable, 1) = 1
              AND COALESCE(p.{tier}, 0) > 0
              AND (
                    p.product_id LIKE ? COLLATE NOCASE
                    OR p.product_name LIKE ? COLLATE NOCASE
              )
              AND NOT EXISTS (
                  SELECT 1 FROM supplier_state s
                  WHERE s.supplier = p.supplier AND s.closed = 1
              )
            ORDER BY CASE WHEN p.product_id = ? COLLATE NOCASE THEN 0 ELSE 1 END,
                     p.product_id COLLATE NOCASE
            LIMIT ?
            """,
            (f"%{search}%", f"%{search}%", search, limit),
        ).fetchall()
        return [{**dict(row), "tier": tier} for row in rows]
    finally:
        conn.close()


def get_mobile_pending_orders(*, rep_id=None, limit=200):
    limit = max(1, min(int(limit), 500))
    conn = get_db_connection()
    try:
        where_clause = "WHERE o.seller_id = ?" if rep_id is not None else ""
        params = (rep_id, limit) if rep_id is not None else (limit,)
        rows = conn.execute(
            f"""
            SELECT o.*, r.code AS seller_code, r.name AS seller_name,
                   COUNT(v.id) AS voucher_count,
                   SUM(CASE WHEN v.status = 'pending' THEN 1 ELSE 0 END)
                       AS pending_count,
                   SUM(CASE WHEN v.status = 'converted' THEN 1 ELSE 0 END)
                       AS converted_count,
                   SUM(CASE WHEN v.status = 'cancelled' THEN 1 ELSE 0 END)
                       AS cancelled_count
            FROM mobile_pending_orders o
            JOIN sales_reps r ON r.id = o.seller_id
            LEFT JOIN mobile_pending_vouchers v ON v.mobile_order_id = o.id
            {where_clause}
            GROUP BY o.id
            ORDER BY CASE WHEN o.status = 'open' THEN 0 ELSE 1 END,
                     o.created_at DESC, o.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def close_mobile_pending_order(mobile_order_id, rep_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            """
            SELECT * FROM mobile_pending_orders
            WHERE id = ? AND seller_id = ?
            """,
            (mobile_order_id, rep_id),
        ).fetchone()
        if order is None:
            raise LookupError("Mobile pending order not found.")
        if order["status"] == "closed":
            conn.commit()
            return dict(order)
        pending_count = conn.execute(
            """
            SELECT COUNT(*) AS count FROM mobile_pending_vouchers
            WHERE mobile_order_id = ? AND status IN ('pending', 'converting')
            """,
            (mobile_order_id,),
        ).fetchone()["count"]
        if pending_count:
            raise ValueError("This Mobile Order still has pending vouchers.")
        conn.execute(
            """
            UPDATE mobile_pending_orders
            SET status = 'closed', closed_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'open'
            """,
            (mobile_order_id,),
        )
        closed = conn.execute(
            "SELECT * FROM mobile_pending_orders WHERE id = ?",
            (mobile_order_id,),
        ).fetchone()
        conn.commit()
        return dict(closed)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def claim_mobile_pending_voucher(pending_voucher_id, rep_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM mobile_pending_vouchers WHERE id = ?",
            (pending_voucher_id,),
        ).fetchone()
        if row is None:
            raise LookupError("Pending voucher not found.")
        if row["seller_id"] != rep_id:
            raise PermissionError("This pending voucher belongs to another seller.")
        if row["status"] == "pending":
            conn.execute(
                """
                UPDATE mobile_pending_vouchers
                SET status = 'converting', updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'pending'
                """,
                (pending_voucher_id,),
            )
            row = conn.execute(
                "SELECT * FROM mobile_pending_vouchers WHERE id = ?",
                (pending_voucher_id,),
            ).fetchone()
        items = conn.execute(
            """
            SELECT i.product_pk, i.product_generation, i.quantity, i.tier,
                   i.product_id, p.sellable, p.generation
            FROM mobile_pending_voucher_items i
            LEFT JOIN products p ON p.id = i.product_pk
            WHERE i.pending_voucher_id = ?
            ORDER BY i.id
            """,
            (pending_voucher_id,),
        ).fetchall()
        if row["status"] in {"pending", "converting"}:
            unavailable = next(
                (
                    item for item in items
                    if (
                        item["sellable"] is None
                        or not item["sellable"]
                        or item["generation"] != item["product_generation"]
                    )
                ),
                None,
            )
            if unavailable is not None:
                raise ValueError(
                    f"{unavailable['product_id']} changed, is inactive, or is not sellable."
                )
        conn.commit()
        return {**dict(row), "items": [dict(item) for item in items]}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finalize_mobile_pending_voucher(pending_voucher_id, rep_id, order_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM mobile_pending_vouchers WHERE id = ?",
            (pending_voucher_id,),
        ).fetchone()
        if row is None:
            raise LookupError("Pending voucher not found.")
        if row["seller_id"] != rep_id:
            raise PermissionError("This pending voucher belongs to another seller.")
        if row["status"] == "converted" and row["order_id"] == order_id:
            conn.commit()
            return dict(row)
        if row["status"] != "converting":
            raise ValueError("Pending voucher is no longer available for conversion.")
        conn.execute(
            """
            UPDATE mobile_pending_vouchers
            SET status = 'converted', order_id = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'converting'
            """,
            (order_id, pending_voucher_id),
        )
        updated = conn.execute(
            "SELECT * FROM mobile_pending_vouchers WHERE id = ?",
            (pending_voucher_id,),
        ).fetchone()
        conn.commit()
        return dict(updated)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def release_mobile_pending_voucher(pending_voucher_id, rep_id):
    conn = get_db_connection()
    try:
        conn.execute(
            """
            UPDATE mobile_pending_vouchers
            SET status = 'pending', updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND seller_id = ? AND status = 'converting'
            """,
            (pending_voucher_id, rep_id),
        )
        conn.commit()
    finally:
        conn.close()


def cancel_mobile_pending_voucher(pending_voucher_id, rep_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM mobile_pending_vouchers WHERE id = ?",
            (pending_voucher_id,),
        ).fetchone()
        if row is None:
            raise LookupError("Pending voucher not found.")
        if row["seller_id"] != rep_id:
            raise PermissionError("This pending voucher belongs to another seller.")
        if row["status"] == "pending":
            conn.execute(
                """
                UPDATE mobile_pending_vouchers
                SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'pending'
                """,
                (pending_voucher_id,),
            )
            row = conn.execute(
                "SELECT * FROM mobile_pending_vouchers WHERE id = ?",
                (pending_voucher_id,),
            ).fetchone()
        conn.commit()
        return dict(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_mobile_deliveries(rep_id, delivery_date=None):
    conn = get_db_connection()
    try:
        orders = conn.execute("""
            SELECT o.id, o.outlet_name, o.total_retail, o.created_at,
                   outlet.area
            FROM orders o
            LEFT JOIN outlets outlet ON outlet.id = o.outlet_id
            JOIN delivery_assignments da
              ON da.order_id = o.id AND da.rep_id = o.delivery_rep_id AND da.active = 1
            WHERE o.delivery_rep_id = ? AND o.status = 'New'
            ORDER BY o.created_at, o.id
        """, (rep_id,)).fetchall()
        result = []
        for order in orders:
            items = conn.execute("""
                SELECT oi.id, oi.product_id, oi.product_name,
                       oi.unit_retail,
                       oi.quantity - COALESCE(SUM(dai.quantity), 0) AS quantity
                FROM order_items oi
                LEFT JOIN delivery_attempt_items dai ON dai.order_item_id = oi.id
                WHERE oi.order_id = ?
                GROUP BY oi.id
                HAVING oi.quantity - COALESCE(SUM(dai.quantity), 0) > 0
                ORDER BY oi.id
            """, (order["id"],)).fetchall()
            result.append({
                "id": order["id"],
                "outlet_name": order["outlet_name"],
                "area": order["area"] or "",
                "created_at": order["created_at"],
                "total_retail": float(order["total_retail"] or 0),
                "items": [
                    {
                        "id": item["id"],
                        "product_id": item["product_id"],
                        "product_name": item["product_name"],
                        "quantity": item["quantity"],
                        "unit_retail": float(item["unit_retail"] or 0),
                    }
                    for item in items
                ],
            })
            delivered_value = conn.execute("""
                SELECT COALESCE(SUM(dai.quantity * oi.unit_retail), 0) AS total
                FROM delivery_attempt_items dai
                JOIN order_items oi ON oi.id = dai.order_item_id
                JOIN delivery_attempts a ON a.id = dai.attempt_id
                WHERE a.order_id = ?
            """, (order["id"],)).fetchone()["total"]
            collected_cash = conn.execute("""
                SELECT COALESCE(SUM(cash_collected), 0) AS total
                FROM delivery_attempts WHERE order_id = ?
            """, (order["id"],)).fetchone()["total"]
            remaining_item_value = sum(
                float(item["quantity"] or 0) * float(item["unit_retail"] or 0)
                for item in items
            )
            result[-1]["cash_collectable"] = max(
                0.0,
                min(
                    float(order["total_retail"] or 0) - float(collected_cash or 0),
                    float(delivered_value or 0) + remaining_item_value - float(collected_cash or 0),
                ),
            )

        pending_cash_query = """
            SELECT a.id, a.order_id, a.cash_collected, a.created_at,
                   o.outlet_name
            FROM delivery_attempts a
            JOIN orders o ON o.id = a.order_id
            LEFT JOIN delivery_handover_items hi ON hi.attempt_id = a.id
            WHERE a.rep_id = ? AND a.result = 'delivered'
              AND a.cash_collected > 0 AND hi.attempt_id IS NULL
        """
        args = [rep_id]
        if delivery_date:
            pending_cash_query += " AND substr(a.created_at, 1, 10) = ?"
            args.append(delivery_date)
        pending_cash_query += " ORDER BY a.created_at, a.id"
        pending_cash = conn.execute(pending_cash_query, args).fetchall()
        return {
            "orders": result,
            "pending_cash": [dict(row) for row in pending_cash],
            "pending_cash_total": sum(float(row["cash_collected"]) for row in pending_cash),
        }
    finally:
        conn.close()


def get_mobile_orders(rep_id, limit=50):
    """Return recent orders belonging only to one authenticated mobile rep."""
    limit = max(1, min(int(limit), 100))
    conn = get_db_connection()
    try:
        orders = conn.execute(
            """
            SELECT id, outlet_name, status, created_at,
                   COALESCE(total_due, total_retail, 0) AS total_due,
                   invoice_discount, price_mismatch
            FROM orders
            WHERE rep_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (rep_id, limit),
        ).fetchall()
        results = []
        for order in orders:
            items = conn.execute(
                """
                SELECT product_id, product_name, quantity,
                       selected_tier AS tier,
                       COALESCE(unit_price, unit_retail, 0) AS unit_price,
                       COALESCE(line_discount, 0) AS line_discount
                FROM order_items
                WHERE order_id = ?
                ORDER BY id
                """,
                (order["id"],),
            ).fetchall()
            order_items = []
            for item in items:
                line_total = max(
                    float(item["quantity"] or 0) * float(item["unit_price"] or 0)
                    - float(item["line_discount"] or 0),
                    0.0,
                )
                order_items.append({**dict(item), "line_total": round(line_total, 2)})
            results.append({
                **dict(order),
                "price_mismatch": bool(order["price_mismatch"]),
                "items": order_items,
            })
        return results
    finally:
        conn.close()


def record_mobile_delivery_attempt(
    rep_id,
    client_attempt_id,
    order_id,
    result,
    *,
    failure_reason="",
    note="",
    cash_collected=0,
    visit_location=None,
    delivered_items=None,
):
    if not isinstance(result, str) or result not in {"delivered", "failed"}:
        raise ValueError("Choose a valid delivery outcome.")
    if not isinstance(failure_reason, str) or not isinstance(note, str):
        raise ValueError("Delivery notes must be text.")
    failure_reason = failure_reason.strip()
    note = note.strip()
    if len(failure_reason) > 200 or len(note) > 500:
        raise ValueError("Delivery notes are too long.")
    if result == "failed" and not failure_reason:
        raise ValueError("Enter a reason for the failed delivery.")
    if result == "failed":
        cash_collected = 0
    if isinstance(cash_collected, bool):
        raise ValueError("Collected cash must be a valid non-negative amount.")
    try:
        cash_collected = float(cash_collected)
    except (TypeError, ValueError):
        raise ValueError("Collected cash must be a valid non-negative amount.") from None
    if not math.isfinite(cash_collected) or cash_collected < 0:
        raise ValueError("Collected cash must be a valid non-negative amount.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute("""
            SELECT id FROM delivery_attempts
            WHERE rep_id = ? AND client_attempt_id = ?
        """, (rep_id, client_attempt_id)).fetchone()
        if prior:
            conn.commit()
            return {"attempt_id": prior["id"], "already_synced": True}

        order = conn.execute("""
            SELECT id, status, delivery_rep_id, total_retail
            FROM orders WHERE id = ?
        """, (order_id,)).fetchone()
        if (
            order is None
            or order["status"] != "New"
            or order["delivery_rep_id"] != rep_id
        ):
            raise ValueError("This order is no longer assigned to you for delivery.")
        assignment = conn.execute("""
            SELECT stock_location_id FROM delivery_assignments
            WHERE order_id = ? AND rep_id = ? AND active = 1
            LIMIT 1
        """, (order_id, rep_id)).fetchone()
        if assignment is None:
            raise ValueError("This order is no longer assigned to you for delivery.")
        stock_location_id = _validated_stock_location_id(
            conn, assignment["stock_location_id"]
        )

        location = visit_location or {}
        if result == "delivered":
            items = conn.execute("""
                SELECT oi.id AS order_item_id, oi.product_pk, oi.product_generation,
                       oi.quantity, oi.unit_retail,
                       COALESCE(SUM(dai.quantity), 0) AS delivered_quantity,
                       p.id, p.product_id, p.product_name, p.unit, p.generation
                FROM order_items oi
                LEFT JOIN delivery_attempt_items dai ON dai.order_item_id = oi.id
                LEFT JOIN products p ON p.id = oi.product_pk
                WHERE oi.order_id = ?
                GROUP BY oi.id
                ORDER BY oi.id
            """, (order_id,)).fetchall()
            if not items or any(
                item["product_pk"] is None
                or item["id"] is None
                or item["generation"] != item["product_generation"]
                for item in items
            ):
                raise ValueError(
                    "This order has no safe inventory identity snapshot. Ask an admin to review it."
                )
            remaining_by_id = {
                item["order_item_id"]: max(
                    0.0, float(item["quantity"] or 0) - float(item["delivered_quantity"] or 0)
                )
                for item in items
            }
            if delivered_items is None:
                quantities = dict(remaining_by_id)
            else:
                if not isinstance(delivered_items, list) or not delivered_items:
                    raise ValueError("Choose at least one delivered item quantity.")
                quantities = {}
                for line in delivered_items:
                    if not isinstance(line, dict):
                        raise ValueError("Invalid delivered item quantity.")
                    raw_item_id = line.get("order_item_id")
                    raw_quantity = line.get("quantity")
                    if (
                        isinstance(raw_item_id, bool)
                        or isinstance(raw_item_id, float) and not raw_item_id.is_integer()
                        or isinstance(raw_quantity, bool)
                    ):
                        raise ValueError("Delivered item quantities must be valid numbers.")
                    try:
                        item_id = int(raw_item_id)
                        quantity = float(raw_quantity)
                    except (TypeError, ValueError):
                        raise ValueError("Delivered item quantities must be valid numbers.") from None
                    if (
                        item_id in quantities
                        or item_id not in remaining_by_id
                        or not math.isfinite(quantity)
                        or quantity <= 0
                        or quantity > remaining_by_id[item_id] + 1e-9
                    ):
                        raise ValueError("Delivered quantities must be positive and no greater than the remaining order quantities.")
                    quantities[item_id] = quantity
            if not quantities:
                raise ValueError("Choose at least one delivered item quantity.")
            subtotal = sum(
                float(item["unit_retail"] or 0) * quantities.get(item["order_item_id"], 0)
                for item in items
            )
            previously_delivered_value = sum(
                float(item["unit_retail"] or 0) * float(item["delivered_quantity"] or 0)
                for item in items
            )
            previously_collected = conn.execute("""
                SELECT COALESCE(SUM(cash_collected), 0) AS total
                FROM delivery_attempts
                WHERE order_id = ? AND result = 'delivered'
            """, (order_id,)).fetchone()["total"]
            collectable = max(
                0.0,
                min(
                    float(order["total_retail"] or 0) - float(previously_collected or 0),
                    previously_delivered_value + subtotal - float(previously_collected or 0),
                ),
            )
            if cash_collected > collectable + 1e-9:
                raise ValueError("Collected cash cannot exceed the unpaid value of delivered items.")
            if cash_collected + float(previously_collected or 0) > float(order["total_retail"] or 0) + 1e-9:
                raise ValueError("Collected cash cannot exceed the order total.")
            attempt_id = conn.execute("""
                INSERT INTO delivery_attempts
                    (order_id, rep_id, client_attempt_id, result, note,
                     cash_collected, latitude, longitude, accuracy, stock_location_id)
                VALUES (?, ?, ?, 'delivered', ?, ?, ?, ?, ?, ?)
            """, (
                order_id, rep_id, client_attempt_id, note, cash_collected,
                location.get("latitude"), location.get("longitude"),
                location.get("accuracy"), stock_location_id,
            )).lastrowid
            for item in items:
                quantity = quantities.get(item["order_item_id"], 0)
                if quantity <= 0:
                    continue
                _record_stock_movement(
                    conn,
                    item,
                    -quantity,
                    "sale_delivery",
                    f"Order #{order_id}",
                    f"Delivery attempt #{attempt_id}",
                    f"rep:{rep_id}",
                    location_id=stock_location_id,
                )
                conn.execute("""
                    INSERT INTO delivery_attempt_items
                        (attempt_id, order_item_id, product_pk,
                         product_generation, quantity)
                    VALUES (?, ?, ?, ?, ?)
                """, (
                    attempt_id,
                    item["order_item_id"],
                    item["product_pk"],
                    item["product_generation"],
                    quantity,
                ))
            completed = all(
                float(item["delivered_quantity"] or 0) + quantities.get(item["order_item_id"], 0)
                >= float(item["quantity"] or 0) - 1e-9
                for item in items
            )
            if completed:
                conn.execute(
                    "UPDATE orders SET status = 'Fulfilled' WHERE id = ?",
                    (order_id,),
                )
        else:
            attempt_id = conn.execute("""
                INSERT INTO delivery_attempts
                    (order_id, rep_id, client_attempt_id, result,
                     failure_reason, note, latitude, longitude, accuracy,
                     stock_location_id)
                VALUES (?, ?, ?, 'failed', ?, ?, ?, ?, ?, ?)
            """, (
                order_id, rep_id, client_attempt_id, failure_reason, note,
                location.get("latitude"), location.get("longitude"),
                location.get("accuracy"), stock_location_id,
            )).lastrowid
            conn.execute(
                "UPDATE orders SET status = 'Cancelled' WHERE id = ?",
                (order_id,),
            )

        if result == "failed" or (result == "delivered" and completed):
            conn.execute(
                "UPDATE delivery_assignments SET active = 0 WHERE order_id = ? AND active = 1",
                (order_id,),
            )
        conn.commit()
        return {"attempt_id": attempt_id, "already_synced": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_delivery_gps_review_reps():
    conn = get_db_connection()
    try:
        rows = conn.execute("""
            SELECT DISTINCT r.id, r.code, r.name
            FROM delivery_attempts a
            JOIN sales_reps r ON r.id = a.rep_id
            WHERE a.result = 'delivered'
            ORDER BY r.code COLLATE NOCASE, r.name COLLATE NOCASE
        """).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_delivery_gps_mismatches(
    *, include_reviewed=False, rep_id=None, from_date=None, to_date=None
):
    threshold = get_delivery_gps_settings()["mismatch_threshold_m"]
    conn = get_db_connection()
    try:
        query = """
            SELECT a.id AS attempt_id, a.order_id, a.result, a.failure_reason,
                   a.note, a.latitude AS delivery_lat, a.longitude AS delivery_lng,
                   a.accuracy AS delivery_accuracy, a.created_at,
                   o.outlet_name, o.rep_name AS sales_rep_name,
                   r.code AS delivery_rep_code, r.name AS delivery_rep_name,
                   CASE WHEN v.latitude IS NOT NULL AND v.longitude IS NOT NULL
                        THEN v.latitude ELSE outlet.lat END AS sale_lat,
                   CASE WHEN v.latitude IS NOT NULL AND v.longitude IS NOT NULL
                        THEN v.longitude ELSE outlet.lng END AS sale_lng,
                   CASE WHEN v.latitude IS NOT NULL AND v.longitude IS NOT NULL
                        THEN v.accuracy ELSE NULL END AS sale_accuracy,
                   review.reviewed_by, review.reviewed_at
            FROM delivery_attempts a
            JOIN orders o ON o.id = a.order_id
            LEFT JOIN sales_reps r ON r.id = a.rep_id
            LEFT JOIN outlet_visits v ON v.order_id = o.id
            LEFT JOIN outlets outlet ON outlet.id = o.outlet_id
            LEFT JOIN delivery_gps_reviews review ON review.attempt_id = a.id
            WHERE a.result = 'delivered'
              AND a.latitude IS NOT NULL AND a.longitude IS NOT NULL
        """
        args = []
        if rep_id:
            query += " AND a.rep_id = ?"
            args.append(rep_id)
        if from_date:
            query += " AND substr(a.created_at, 1, 10) >= ?"
            args.append(from_date)
        if to_date:
            query += " AND substr(a.created_at, 1, 10) <= ?"
            args.append(to_date)
        query += " ORDER BY a.created_at DESC, a.id DESC"
        rows = conn.execute(query, args).fetchall()
    finally:
        conn.close()

    mismatches = []
    for row in rows:
        mismatch = dict(row)
        distance = _outlet_distance_meters(
            {"lat": mismatch["sale_lat"], "lng": mismatch["sale_lng"]},
            {"lat": mismatch["delivery_lat"], "lng": mismatch["delivery_lng"]},
        )
        if distance is None:
            continue
        adjusted_gap = max(
            0.0,
            distance
            - max(0.0, float(mismatch["sale_accuracy"] or 0))
            - max(0.0, float(mismatch["delivery_accuracy"] or 0)),
        )
        if adjusted_gap <= threshold:
            continue
        if mismatch["reviewed_at"] and not include_reviewed:
            continue
        mismatch["distance_m"] = distance
        mismatch["adjusted_gap_m"] = adjusted_gap
        mismatch["threshold_m"] = threshold
        mismatches.append(mismatch)
    return mismatches


def mark_delivery_gps_mismatch_reviewed(attempt_id, *, actor=""):
    mismatch = next(
        (
            row for row in get_delivery_gps_mismatches(include_reviewed=True)
            if row["attempt_id"] == attempt_id
        ),
        None,
    )
    if mismatch is None:
        raise ValueError("This delivery does not currently exceed the GPS threshold.")
    if mismatch["reviewed_at"]:
        raise ValueError("This GPS mismatch has already been reviewed.")

    conn = get_db_connection()
    try:
        conn.execute(
            """
            INSERT INTO delivery_gps_reviews (attempt_id, reviewed_by)
            VALUES (?, ?)
            """,
            (attempt_id, str(actor or "")[:120]),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise ValueError("This GPS mismatch has already been reviewed.") from exc
    finally:
        conn.close()


def create_mobile_delivery_handover(
    rep_id,
    client_handover_id,
    attempt_ids,
    declared_cash,
    handover_date,
    *,
    note="",
):
    if isinstance(declared_cash, bool):
        raise ValueError("Declared cash must be a valid non-negative amount.")
    try:
        declared_cash = float(declared_cash)
    except (TypeError, ValueError):
        raise ValueError("Declared cash must be a valid non-negative amount.") from None
    if not math.isfinite(declared_cash) or declared_cash < 0:
        raise ValueError("Declared cash must be a valid non-negative amount.")
    if not isinstance(note, str):
        raise ValueError("Handover note must be text.")
    note = note.strip()
    if len(note) > 500:
        raise ValueError("Handover note must be 500 characters or fewer.")
    if not isinstance(attempt_ids, list) or not attempt_ids or len(attempt_ids) > 100:
        raise ValueError("Select between 1 and 100 delivery collections.")
    if any(
        isinstance(value, bool)
        or (isinstance(value, float) and not value.is_integer())
        for value in attempt_ids
    ):
        raise ValueError("Delivery collection selection is invalid.")
    try:
        attempt_ids = [int(value) for value in attempt_ids]
    except (TypeError, ValueError):
        raise ValueError("Delivery collection selection is invalid.") from None
    if any(value < 1 for value in attempt_ids) or len(set(attempt_ids)) != len(attempt_ids):
        raise ValueError("Delivery collection selection is invalid.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute("""
            SELECT id, status FROM delivery_handovers
            WHERE rep_id = ? AND client_handover_id = ?
        """, (rep_id, client_handover_id)).fetchone()
        if prior:
            conn.commit()
            return {
                "handover_id": prior["id"],
                "already_synced": True,
            }

        records = conn.execute(f"""
            SELECT a.id, a.cash_collected, a.created_at, hi.attempt_id AS assigned_handover
            FROM delivery_attempts a
            LEFT JOIN delivery_handover_items hi ON hi.attempt_id = a.id
            WHERE a.rep_id = ? AND a.result = 'delivered'
              AND a.id IN ({','.join('?' for _ in attempt_ids)})
            ORDER BY a.id
        """, (rep_id, *attempt_ids)).fetchall()
        if len(records) != len(attempt_ids):
            raise ValueError("One or more selected cash collections are unavailable.")
        if any(record["assigned_handover"] is not None for record in records):
            raise ValueError("A selected cash collection is already included in a handover.")
        if any(str(record["created_at"])[:10] != handover_date for record in records):
            raise ValueError("Selected cash collections must be from the handover date.")
        expected = sum(float(record["cash_collected"]) for record in records)
        if abs(expected - declared_cash) > 0.01:
            raise ValueError("Declared cash must match the selected delivery collections.")
        handover_id = conn.execute("""
            INSERT INTO delivery_handovers
                (rep_id, handover_date, client_handover_id, declared_cash, note)
            VALUES (?, ?, ?, ?, ?)
        """, (rep_id, handover_date, client_handover_id, declared_cash, note)).lastrowid
        conn.executemany("""
            INSERT INTO delivery_handover_items (handover_id, attempt_id, amount)
            VALUES (?, ?, ?)
        """, [
            (handover_id, record["id"], record["cash_collected"])
            for record in records
        ])
        conn.commit()
        return {"handover_id": handover_id, "already_synced": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_delivery_handovers(handover_date=None):
    conn = get_db_connection()
    try:
        query = """
            SELECT h.*, r.code, r.name AS rep_name,
                   COALESCE(SUM(hi.amount), 0) AS expected_cash
            FROM delivery_handovers h
            JOIN sales_reps r ON r.id = h.rep_id
            LEFT JOIN delivery_handover_items hi ON hi.handover_id = h.id
        """
        args = ()
        if handover_date:
            query += " WHERE h.handover_date = ?"
            args = (handover_date,)
        query += " GROUP BY h.id ORDER BY h.created_at DESC, h.id DESC"
        return [dict(row) for row in conn.execute(query, args).fetchall()]
    finally:
        conn.close()


def verify_delivery_handover(handover_id, received_cash, *, actor=""):
    if isinstance(received_cash, bool):
        raise ValueError("Received cash must be a valid non-negative amount.")
    try:
        received_cash = float(received_cash)
    except (TypeError, ValueError):
        raise ValueError("Received cash must be a valid non-negative amount.") from None
    if not math.isfinite(received_cash) or received_cash < 0:
        raise ValueError("Received cash must be a valid non-negative amount.")
    actor = str(actor or "").strip()
    if not actor or len(actor) > 120:
        raise ValueError("A valid verifier is required.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        handover = conn.execute(
            "SELECT status FROM delivery_handovers WHERE id = ?", (handover_id,)
        ).fetchone()
        if handover is None:
            raise ValueError("Handover not found.")
        if handover["status"] != "pending":
            raise ValueError("This handover has already been verified.")
        conn.execute("""
            UPDATE delivery_handovers
            SET received_cash = ?, status = 'verified', verified_by = ?,
                verified_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (received_cash, actor, handover_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def detect_duplicate_product_ids(rows):
    """Return normalized duplicate IDs seen in a list of rows/dicts.

    Example return value:
    {
        "GTM-0001": {
            "count": 2,
            "values": ["GTM - 0001", "GTM-0001"],
        }
    }
    """
    seen = {}
    for row in rows:
        if isinstance(row, dict):
            raw = row.get("Product ID")
        else:
            raw = row

        if raw is None or pd.isna(raw):
            continue

        value = str(raw).strip()
        if not value:
            continue

        normalized = value.replace(" ", "").upper()
        bucket = seen.setdefault(normalized, {"count": 0, "values": []})
        bucket["count"] += 1
        bucket["values"].append(value)

    return {
        norm: info for norm, info in sorted(seen.items()) if info["count"] > 1
    }


def build_cleaned_catalog_frame(df):
    """Drop blank rows and keep only the first occurrence of each Product ID
    after normalizing spaces/case."""
    if df is None or df.empty:
        return df.copy() if df is not None else pd.DataFrame()

    cleaned = df.copy()
    if "Product ID" not in cleaned.columns:
        return cleaned

    cleaned["Product ID"] = cleaned["Product ID"].map(
        lambda v: "" if v is None or pd.isna(v) else str(v).strip()
    )

    keep_mask = []
    seen = set()
    for _, row in cleaned.iterrows():
        raw = row.get("Product ID")
        if raw is None or str(raw).strip() == "":
            keep_mask.append(False)
            continue

        normalized = str(raw).replace(" ", "").upper()
        if normalized in seen:
            keep_mask.append(False)
            continue

        seen.add(normalized)
        keep_mask.append(True)

    return cleaned.loc[keep_mask].reset_index(drop=True)


def get_duplicate_product_ids_in_db():
    """List duplicates currently stored in the live SQLite catalog."""
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT product_id, product_name FROM products WHERE TRIM(COALESCE(product_id, '')) != '' ORDER BY product_id ASC"
    ).fetchall()
    conn.close()
    return detect_duplicate_product_ids([dict(r) for r in rows])


_GTM_ID_PATTERN = re.compile(r"^gtm\s*-\s*(\d+)$", re.IGNORECASE)


def _highest_historical_gtm_number(conn):
    max_num = 0
    for table, column in (
        ("products", "product_id"),
        ("price_history", "product_id"),
        ("activity_log", "product_id"),
    ):
        for row in conn.execute(f"SELECT {column} AS pid FROM {table}").fetchall():
            match = _GTM_ID_PATTERN.match((row["pid"] or "").strip())
            if match:
                max_num = max(max_num, int(match.group(1)))
    return max_num


def _seed_id_counter_if_missing(conn):
    """Shared by peek/reserve: if id_counter somehow still has no row at
    call time (shouldn't happen after init_db()'s migration, but a
    fallback here is cheap insurance), seed it from the highest
    'GTM - ####' number that has EVER appeared in products, price_history,
    or activity_log - never just current products, since that's exactly
    what let deleted products' old IDs get reused (see init_db)."""

    row = conn.execute("SELECT next_number FROM id_counter WHERE id = 1").fetchone()
    max_num = _highest_historical_gtm_number(conn)
    minimum_next_num = max_num + 1

    if row is None:
        conn.execute(
            "INSERT INTO id_counter (id, next_number) VALUES (1, ?)",
            (minimum_next_num,),
        )
        return minimum_next_num

    if row["next_number"] < minimum_next_num:
        conn.execute(
            "UPDATE id_counter SET next_number = ? WHERE id = 1",
            (minimum_next_num,),
        )
        return minimum_next_num

    return row["next_number"]


def peek_next_product_id():
    """Read-only preview of what the next auto-generated Product ID WOULD
    be, e.g. 'GTM - 0226' - does NOT reserve/consume it. Use this anywhere
    you're just displaying the suggested id (like the Add Product page's
    GET render) - never for an id that will actually be written to a
    product, or two different rows could both display/use the same
    preview number before either commits.

    (Previously the Add Product page's GET route called the
    reserving get_next_product_id() just to show a preview, which meant
    every page load/refresh silently burned a real number AND the number
    shown on the form didn't even match what submit actually assigned,
    since submit reserved a fresh one on top of it.)"""

    conn = get_db_connection()
    next_num = _seed_id_counter_if_missing(conn)
    conn.commit()
    conn.close()
    return f"GTM - {str(next_num).zfill(4)}"


def get_next_product_id(conn=None):
    """Reserves and returns the next auto-generated Product ID, e.g.
    'GTM - 0226'. Backed by the id_counter table, which only ever
    increases - once a number is returned here it's permanently reserved,
    even if that product is later deleted. This replaces the old
    "scan products for the current max GTM - #### and add one" approach,
    which would silently hand a deleted product's old number to a
    completely different new product (e.g. two unrelated products both
    ending up as "GTM - 0244" at different points in time - confusing in
    price_history/activity_log, which key on this business id).

    Only call this at the point an id is ACTUALLY about to be written to
    a new product (form submit / import insert) - use peek_next_product_id()
    for any read-only preview/display, or every page view burns a real
    number whether or not a product ever gets created with it.

    Pass an existing `conn` to reserve the id inside a caller-owned
    connection/transaction instead of opening a new one (the caller is
    then responsible for commit/close) - import_excel_into_db does this
    so ID reservation shares its transaction rather than opening a second,
    competing connection while the first is still mid-transaction, which
    could otherwise trip SQLite's single-writer lock.
    """

    owns_conn = conn is None
    if owns_conn:
        conn = get_db_connection()

    next_num = _seed_id_counter_if_missing(conn)
    conn.execute(
        "UPDATE id_counter SET next_number = ? WHERE id = 1",
        (next_num + 1,),
    )

    if owns_conn:
        conn.commit()
        conn.close()

    return f"GTM - {str(next_num).zfill(4)}"


def get_available_product_ids():
    """Return Product IDs of Out Of Stock products that can be reused.

    These are products with status 'Out Of Stock' that still exist in the
    products table. Reusing their Product ID for a new product avoids
    incrementing the ID counter and keeps history attached to the same
    business key.
    """
    conn = get_db_connection()
    rows = conn.execute(
        """
        SELECT product_id, product_name, id
        FROM products
        WHERE status = 'Out Of Stock' AND TRIM(product_id) != ''
        ORDER BY product_id
        """
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def reuse_product_id(product_id, data):
    """Update an existing Out Of Stock product with new data, reusing its Product ID.

    This is used when adding a "new" product that replaces a discontinued one.
    Instead of creating a new Product ID (which increments the counter),
    we update the existing Out Of Stock product's fields, increment the generation,
    and log a 'product_replaced' activity event with the NEW generation.

    Args:
        product_id: The business Product ID to reuse (e.g., 'GTM - 0001')
        data: Dict with new product data (product_name, retail, wholesale, etc.)

    Returns:
        The internal products.id (pk) of the updated product
    """
    conn = get_db_connection()

    existing = conn.execute(
        "SELECT * FROM products WHERE product_id = ?", (product_id,)
    ).fetchone()

    if existing is None:
        conn.close()
        raise ValueError(f"Product ID {product_id} not found")

    if existing["status"] != "Out Of Stock":
        conn.close()
        raise ValueError(f"Product ID {product_id} is not Out Of Stock (cannot reuse)")

    if (
        (existing["pool_id"] and existing["pool_id"] != existing["id"])
        or conn.execute(
            "SELECT 1 FROM products WHERE pool_id = ? AND id != ? LIMIT 1",
            (existing["id"], existing["id"]),
        ).fetchone()
    ):
        conn.close()
        raise ValueError("Unlink this product's pack family before reusing its ID.")

    stock_total = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) AS quantity FROM stock_balances WHERE product_pk = ?",
        (existing["id"],),
    ).fetchone()["quantity"]
    if stock_total > 1e-9:
        conn.close()
        raise ValueError(
            f"Product ID {product_id} still has stock on hand and cannot be reused"
        )
    pending_purchase = conn.execute(
        """
        SELECT 1
        FROM purchase_order_items i
        JOIN purchase_orders p ON p.id = i.purchase_order_id
        WHERE i.product_pk = ? AND i.generation = ?
          AND p.status IN ('open', 'partial')
        LIMIT 1
        """,
        (existing["id"], existing["generation"]),
    ).fetchone()
    if pending_purchase:
        conn.close()
        raise ValueError(
            f"Product ID {product_id} is on an open purchase order and cannot be reused"
        )

    old_name = existing["product_name"]
    old_gen = existing["generation"] if "generation" in existing.keys() else 1
    new_gen = old_gen + 1

    # Delete old image files since this is a new product reusing the ID
    # Import here to avoid circular imports
    try:
        from services import delete_product_image_files
        delete_product_image_files(product_id)
    except Exception:
        pass  # Ignore if services not available or no files to delete

    conn.execute(
        """
        UPDATE products SET
            product_name = ?,
            upc = ?,
            unit = ?,
            retail = ?,
            wholesale = ?,
            base_price = ?,
            actual_base = ?,
            b2c = ?,
            risk_pct = ?,
            sellable = 1,
            category = ?,
            status = ?,
            description = ?,
            supplier = ?,
            has_image = ?,
            generation = ?
        WHERE product_id = ?
        """,
        (
            data.get("product_name", ""),
            data.get("upc", 0),
            data.get("unit", "-"),
            data.get("retail", 0),
            data.get("wholesale", 0),
            data.get("base_price", 0),
            data.get("actual_base"),
            data.get("b2c", 0),
            data.get("risk_pct", 0),
            data.get("category", "General"),
            data.get("status", "In Stock"),
            data.get("description", ""),
            data.get("supplier", ""),
            1 if data.get("has_image") else 0,
            new_gen,
            product_id,
        ),
    )

    _log_activity(
        conn,
        event_type="product_replaced",
        product_id=product_id,
        generation=new_gen,
        product_name=data.get("product_name", ""),
        details=f"Replaced \"{old_name}\" with \"{data.get('product_name', '')}\"",
    )

    conn.commit()

    product_pk = existing["id"]
    conn.close()
    return product_pk


# ------------------------
# Sales reps (managed list, no free typing at order time)
# ------------------------

def get_all_reps():
    """All reps, active and inactive - for the admin management page."""
    conn = get_db_connection()
    rows = conn.execute(
        """
        SELECT id, code, name, active, mobile_username, team,
               CASE WHEN mobile_token_hash IS NOT NULL THEN 1 ELSE 0 END
                   AS mobile_session_active
        FROM sales_reps
        ORDER BY code ASC, name ASC
        """
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_active_reps():
    """Only active reps - this is what populates the order-form picker."""
    conn = get_db_connection()
    rows = conn.execute(
        """
        SELECT id, code, name, active, team
        FROM sales_reps
        WHERE active = 1
        ORDER BY code ASC, name ASC
        """
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_rep(rep_id):
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT id, code, name, active, mobile_username, team
        FROM sales_reps
        WHERE id = ?
        """,
        (rep_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def rep_label(rep):
    """The exact string stored on an order / shown in the picker,
    e.g. 'T-1 (Myu Latt Aung)'."""
    code = (rep.get("code") or "").strip()
    name = (rep.get("name") or "").strip()
    if code and name:
        return f"{code} ({name})"
    return code or name


def add_rep(code, name, username=None, password_hash=None, team=""):
    conn = get_db_connection()
    conn.execute(
        """
        INSERT INTO sales_reps
            (code, name, active, mobile_username, mobile_password_hash, team)
        VALUES (?, ?, 1, ?, ?, ?)
        """,
        (code, name, username, password_hash, str(team or "").strip()),
    )
    _capture_way_day(conn, _way_local_date())
    conn.commit()
    conn.close()


_UNSET = object()


def update_rep(
    rep_id, code, name, active, username=_UNSET, password_hash=None, team=_UNSET
):
    conn = get_db_connection()
    existing = conn.execute(
        "SELECT mobile_username, mobile_password_hash, mobile_token_hash, team "
        "FROM sales_reps WHERE id = ?",
        (rep_id,),
    ).fetchone()
    if existing is None:
        conn.close()
        return
    if team is _UNSET:
        team = existing["team"]

    if username is _UNSET:
        username = existing["mobile_username"]
        password_hash = existing["mobile_password_hash"]
        token_hash = existing["mobile_token_hash"] if active else None
    else:
        if username:
            password_hash = password_hash or existing["mobile_password_hash"]
        else:
            password_hash = None
        credentials_changed = (
            username != existing["mobile_username"]
            or (password_hash is not None and password_hash != existing["mobile_password_hash"])
        )
        token_hash = None if credentials_changed or not active else existing["mobile_token_hash"]

    conn.execute(
        """
        UPDATE sales_reps
        SET code = ?, name = ?, active = ?, mobile_username = ?,
            mobile_password_hash = ?, mobile_token_hash = ?, team = ?,
            mobile_device_name = CASE WHEN ? IS NULL THEN '' ELSE mobile_device_name END,
            mobile_user_agent = CASE WHEN ? IS NULL THEN '' ELSE mobile_user_agent END,
            mobile_session_started_at = CASE WHEN ? IS NULL THEN NULL ELSE mobile_session_started_at END,
            mobile_last_seen_at = CASE WHEN ? IS NULL THEN NULL ELSE mobile_last_seen_at END
        WHERE id = ?
        """,
        (
            code, name, 1 if active else 0, username, password_hash,
            token_hash, str(team or "").strip(),
            token_hash, token_hash, token_hash, token_hash, rep_id,
        ),
    )
    _capture_way_day(conn, _way_local_date())
    conn.commit()
    conn.close()


def delete_rep(rep_id):
    conn = get_db_connection()
    try:
        if conn.execute("""
            SELECT 1 FROM delivery_assignments WHERE rep_id = ? LIMIT 1
        """, (rep_id,)).fetchone() or conn.execute("""
            SELECT 1 FROM delivery_attempts WHERE rep_id = ? LIMIT 1
        """, (rep_id,)).fetchone() or conn.execute("""
            SELECT 1 FROM delivery_handovers WHERE rep_id = ? LIMIT 1
        """, (rep_id,)).fetchone():
            raise ValueError(
                "A rep with delivery history cannot be deleted; deactivate the rep instead."
            )
        conn.execute("DELETE FROM sales_reps WHERE id = ?", (rep_id,))
        _capture_way_day(conn, _way_local_date())
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_way_plan_admin():
    conn = get_db_connection()
    try:
        ways = conn.execute(
            "SELECT way, day, areas, fuel FROM way_areas ORDER BY way, day"
        ).fetchall()
        rotations = conn.execute(
            "SELECT team, week, way FROM way_rotation ORDER BY team, week"
        ).fetchall()
        teams = set(_way_teams(conn))
        teams.update(
            row["team"].strip()
            for row in conn.execute(
                "SELECT DISTINCT team FROM sales_reps WHERE TRIM(team) != ''"
            ).fetchall()
        )
        return {
            "ways": [dict(row) for row in ways],
            "rotations": {
                (row["team"], row["week"]): row["way"] for row in rotations
            },
            "teams": sorted(teams),
            "cycle_anchor": _way_anchor(conn).isoformat(),
        }
    finally:
        conn.close()


def save_way_plan(areas, fuels, rotations, teams, cycle_anchor):
    cleaned_teams = sorted({
        str(team).strip() for team in teams
        if str(team).strip()
    })
    if not cleaned_teams:
        raise ValueError("At least one sales team is required.")
    try:
        anchor = date.fromisoformat(str(cycle_anchor)[:10])
    except (TypeError, ValueError):
        raise ValueError("The cycle anchor must be a valid date.")
    if anchor.weekday() != 0:
        raise ValueError("The cycle anchor must be a Monday.")

    conn = get_db_connection()
    try:
        known_ways = {
            row["way"] for row in conn.execute(
                "SELECT DISTINCT way FROM way_areas"
            ).fetchall()
        }
        team_rows = conn.execute(
            "SELECT DISTINCT team FROM sales_reps WHERE TRIM(team) != ''"
        ).fetchall()
        assigned_teams = {row["team"].strip() for row in team_rows}
        if not assigned_teams.issubset(set(cleaned_teams)):
            raise ValueError("Keep every team currently assigned to a sales rep.")

        conn.execute("BEGIN")
        for key, raw_value in areas.items():
            way, raw_day = key
            day = int(raw_day)
            if way not in known_ways or not 1 <= day <= 6:
                raise ValueError("Invalid Way or weekday.")
            value = str(raw_value or "").strip()
            if len(value) > 2000:
                raise ValueError("Route area text cannot exceed 2,000 characters.")
            fuel_value = fuels.get((way, str(day)), fuels.get((way, day)))
            if fuel_value in (None, ""):
                fuel = None
            else:
                try:
                    fuel = float(fuel_value)
                except (TypeError, ValueError):
                    raise ValueError("Fuel must be a non-negative number.")
                if not math.isfinite(fuel) or fuel < 0:
                    raise ValueError("Fuel must be a non-negative number.")
            conn.execute(
                "UPDATE way_areas SET areas = ?, fuel = ? WHERE way = ? AND day = ?",
                (value, fuel, way, day),
            )

        checked_rotations = {}
        for key, way in rotations.items():
            team, raw_week = key
            week = int(raw_week)
            way = str(way or "").strip()
            if team not in cleaned_teams or not 1 <= week <= 4:
                raise ValueError("Invalid sales team or rotation week.")
            if way and way not in known_ways:
                raise ValueError("Select a Way that exists in the route plan.")
            if way:
                checked_rotations[(team, week)] = way

        conn.execute("DELETE FROM way_rotation")
        conn.executemany(
            "INSERT INTO way_rotation(team, week, way) VALUES (?, ?, ?)",
            [
                (team, week, way)
                for (team, week), way in checked_rotations.items()
            ],
        )
        conn.execute(
            "INSERT INTO way_settings(k, v) VALUES ('teams', ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (json.dumps(cleaned_teams),),
        )
        conn.execute(
            "INSERT INTO way_settings(k, v) VALUES ('cycle_anchor', ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (anchor.isoformat(),),
        )
        _capture_way_day(conn, _way_local_date())
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_way(way):
    way = str(way or "").strip()
    if not way or len(way) > 80:
        raise ValueError("Way name must be between 1 and 80 characters.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM way_areas WHERE way = ? LIMIT 1", (way,)
        ).fetchone():
            raise ValueError("That Way already exists.")
        conn.executemany(
            "INSERT INTO way_areas(way, day, areas) VALUES (?, ?, '')",
            [(way, day) for day in range(1, 7)],
        )
        conn.execute("DELETE FROM way_seed_deleted WHERE way = ?", (way,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_way(way):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN")
        deleted = conn.execute(
            "DELETE FROM way_areas WHERE way = ?", (way,)
        ).rowcount
        if not deleted:
            raise ValueError("Way not found.")
        conn.execute("DELETE FROM way_rotation WHERE way = ?", (way,))
        if way in WAY_SEED_AREAS:
            conn.execute(
                "INSERT OR IGNORE INTO way_seed_deleted(way) VALUES (?)", (way,)
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_way_plan_for_rep(rep_id, on_date=None):
    conn = get_db_connection()
    try:
        today = on_date or _way_local_date()
        _capture_way_day(conn, today)
        conn.commit()
        rep = conn.execute(
            "SELECT id, code, name, team, active FROM sales_reps WHERE id = ?",
            (rep_id,),
        ).fetchone()
        if rep is None or not rep["active"] or not rep["team"].strip():
            return None
        team = rep["team"].strip()
        if team == "Mobile-1":
            return None
        weekday = today.weekday()
        if weekday == 6:
            next_monday = today + timedelta(days=1)
            next_way = _way_for_team(conn, team, next_monday)
            next_row = conn.execute(
                "SELECT areas, fuel FROM way_areas WHERE way = ? AND day = 1",
                (next_way,),
            ).fetchone() if next_way else None
            return {
                "team": team,
                "week": _way_week(conn, today),
                "way": None,
                "day": None,
                "areas": None,
                "fuel": None,
                "sunday": True,
                "next": {
                    "week": _way_week(conn, next_monday),
                    "way": next_way,
                    "areas": next_row["areas"] if next_row else "",
                    "fuel": next_row["fuel"] if next_row else None,
                },
            }
        way = _way_for_team(conn, team, today)
        row = conn.execute(
            "SELECT areas, fuel FROM way_areas WHERE way = ? AND day = ?",
            (way, weekday + 1),
        ).fetchone() if way else None
        return {
            "team": team,
            "week": _way_week(conn, today),
            "way": way,
            "day": weekday + 1,
            "areas": row["areas"] if row else "",
            "fuel": row["fuel"] if row else None,
            "sunday": False,
            "next": None,
        }
    finally:
        conn.close()


def route_way_order(area, order_date=None):
    order_date = order_date or _way_local_date()
    conn = get_db_connection()
    try:
        return _route_way_order(conn, area, order_date)
    finally:
        conn.close()


def get_way_assignment_history(date_from=None, date_to=None):
    try:
        start = date.fromisoformat(str(date_from)[:10]) if date_from else None
        end = date.fromisoformat(str(date_to)[:10]) if date_to else None
    except ValueError:
        raise ValueError("Way history dates must be valid dates.") from None
    if start and end and start > end:
        raise ValueError("The start date must be on or before the end date.")

    conn = get_db_connection()
    try:
        _capture_way_day(conn, _way_local_date())
        conn.commit()
        query = (
            "SELECT snap_date, team, week, way, rep_names "
            "FROM way_assignment_snapshot WHERE 1 = 1"
        )
        params = []
        if start:
            query += " AND snap_date >= ?"
            params.append(start.isoformat())
        if end:
            query += " AND snap_date <= ?"
            params.append(end.isoformat())
        query += " ORDER BY snap_date DESC, team"
        rows = conn.execute(query, params).fetchall()
        history = []
        for row in rows:
            try:
                rep_names = json.loads(row["rep_names"] or "[]")
            except (TypeError, ValueError):
                rep_names = []
            history.append({
                "date": row["snap_date"],
                "team": row["team"],
                "week": row["week"],
                "way": row["way"],
                "rep_names": rep_names,
            })
        return history
    finally:
        conn.close()


# ------------------------
# Sales rep orders ("cart")
# ------------------------

def create_order(
    rep_name, cart_items, outlet_name="", idempotency_key=None,
    invoice_discount=0, *, source="staff", shop_account_id=None,
    shop_session_version=None, offline=False, messenger_outlet_id=None,
):
    """Create an order from a list of {"product_pk": int, "quantity": int}.

    SECURITY: unit prices are NEVER taken from the client. For every line,
    we look up the product's CURRENT price by its internal id and use
    that - so a tampered request claiming a lower price is simply ignored.

    rep_name is expected to already be validated against the active
    sales_reps list by the caller (app.py) before this is called - this
    function just stores whatever string it's given.

    idempotency_key: if provided and an order already exists with this
    exact key, that existing order is returned unchanged instead of
    creating a duplicate - protects against retries after a dropped
    response, or a double-tap that slips past the client-side button
    disable.

    Returns (order_id, total_retail, total_wholesale) on success, or
    (None, None, None) if there were no valid items to order.
    """

    conn = get_db_connection()
    conn.execute("BEGIN IMMEDIATE")

    shop_account = None
    shop_tier = None
    shop_outlet_id = None
    messenger_tier = None
    linked_messenger_outlet_id = None
    self_order_area = ""
    way_assignment = None
    if source == "shop-account":
        shop_account = conn.execute(
            """
            SELECT a.id, a.outlet_id, a.username, a.active, a.session_version,
                   o.name AS outlet_name, o.area AS outlet_area, o.shop_type
            FROM shop_accounts a
            JOIN outlets o ON o.id = a.outlet_id
            WHERE a.id = ?
            """,
            (shop_account_id,),
        ).fetchone()
        if (
            shop_account is None
            or not shop_account["active"]
            or shop_session_version is None
            or shop_account["session_version"] != shop_session_version
        ):
            conn.rollback()
            conn.close()
            raise ValueError("Shop account session is no longer active.")
        shop_tier = shop_price_tier(shop_account["shop_type"])
        if shop_tier is None:
            conn.rollback()
            conn.close()
            raise ValueError("The outlet does not have a supported shop price tier.")
        shop_outlet_id = shop_account["outlet_id"]
        outlet_name = shop_account["outlet_name"]
        self_order_area = shop_account["outlet_area"]
        rep_name = f"Shop account: {shop_account['username']}"
    elif source == "messenger":
        outlet = conn.execute(
            "SELECT id, name, area, shop_type FROM outlets WHERE id = ?",
            (messenger_outlet_id,),
        ).fetchone()
        if outlet is None:
            conn.rollback()
            conn.close()
            raise ValueError("The linked Messenger outlet is no longer available.")
        messenger_tier = shop_price_tier(outlet["shop_type"]) or "retail"
        linked_messenger_outlet_id = outlet["id"]
        outlet_name = outlet["name"]
        self_order_area = outlet["area"]
        rep_name = f"Messenger: {outlet_name}"
    elif source != "staff":
        conn.rollback()
        conn.close()
        raise ValueError("Choose a valid order source.")

    if idempotency_key:
        if source == "shop-account":
            existing = conn.execute(
                """
                SELECT * FROM orders
                WHERE idempotency_key = ? AND shop_account_id = ?
                  AND source = 'shop-account'
                """,
                (idempotency_key, shop_account_id),
            ).fetchone()
        else:
            existing = conn.execute(
                "SELECT * FROM orders WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if existing is not None:
            conn.close()
            return existing["id"], existing["total_retail"], existing["total_wholesale"]

    line_items = []
    total_retail = 0.0
    total_wholesale = 0.0
    selected_subtotal = 0.0
    line_discount_total = 0.0

    for entry in cart_items:
        try:
            pk = int(entry.get("product_pk"))
            qty = int(entry.get("quantity"))
        except (TypeError, ValueError):
            continue

        if qty <= 0:
            continue

        product = conn.execute(
            "SELECT * FROM products WHERE id = ?", (pk,)
        ).fetchone()

        if product is None:
            if source in {"shop-account", "messenger"}:
                conn.rollback()
                conn.close()
                raise ValueError("An ordered product is no longer available.")
            continue

        tier = (
            shop_tier
            if source == "shop-account"
            else (
                messenger_tier
                if source == "messenger"
                else str(entry.get("tier", "retail") or "retail").strip().lower()
            )
        )
        if tier not in {"retail", "wholesale"}:
            conn.rollback()
            conn.close()
            raise ValueError("Choose a valid price tier.")
        if source in {"shop-account", "messenger"}:
            supplier_closed = product["supplier"] and conn.execute(
                "SELECT 1 FROM supplier_state WHERE supplier = ? AND closed = 1",
                (product["supplier"],),
            ).fetchone()
            if (
                int(product["sellable"] if product["sellable"] is not None else 1) != 1
                or supplier_closed
                or float(product[tier] or 0) <= 0
            ):
                conn.rollback()
                conn.close()
                raise ValueError("An ordered product is no longer available.")
            if qty > 999:
                conn.rollback()
                conn.close()
                raise ValueError("Shop order quantities must be between 1 and 999.")
        try:
            line_discount = float(entry.get("discount", 0) or 0)
        except (TypeError, ValueError):
            conn.rollback()
            conn.close()
            raise ValueError("Line discounts must be valid amounts.") from None
        if not math.isfinite(line_discount) or line_discount < 0:
            conn.rollback()
            conn.close()
            raise ValueError("Line discounts must be non-negative amounts.")

        unit_retail = product["retail"]
        unit_wholesale = product["wholesale"]
        line_retail = unit_retail * qty
        line_wholesale = unit_wholesale * qty
        unit_price = unit_retail if tier == "retail" else unit_wholesale
        line_subtotal = unit_price * qty
        line_discount = round(line_discount, 2)
        if line_discount > line_subtotal:
            conn.rollback()
            conn.close()
            raise ValueError("A line discount cannot exceed its line total.")

        line_items.append({
            "product_pk": pk,
            "product_generation": product["generation"],
            "product_id": product["product_id"],
            "product_name": product["product_name"],
            "unit_retail": unit_retail,
            "unit_wholesale": unit_wholesale,
            "quantity": qty,
            "line_retail": line_retail,
            "line_wholesale": line_wholesale,
            "selected_tier": tier,
            "unit_price": unit_price,
            "line_discount": line_discount,
            "actual_base_snapshot": product["actual_base"],
            "base_price_snapshot": product["base_price"],
        })

        total_retail += line_retail
        total_wholesale += line_wholesale
        selected_subtotal += line_subtotal
        line_discount_total += line_discount

    try:
        invoice_discount = float(invoice_discount or 0)
    except (TypeError, ValueError):
        conn.rollback()
        conn.close()
        raise ValueError("Invoice discount must be a valid amount.") from None
    if (
        not math.isfinite(invoice_discount)
        or invoice_discount < 0
        or invoice_discount > selected_subtotal - line_discount_total
    ):
        conn.rollback()
        conn.close()
        raise ValueError("Invoice discount must not exceed the remaining order total.")
    invoice_discount = round(invoice_discount, 2)
    total_due = round(
        selected_subtotal - line_discount_total - invoice_discount, 2
    )
    overstock = (
        _offline_order_overstock(conn, line_items)
        if offline
        else False
    )

    if not line_items:
        conn.rollback()
        conn.close()
        return None, None, None

    outlet_id = (
        shop_outlet_id
        if source == "shop-account"
        else (
            linked_messenger_outlet_id
            if source == "messenger"
            else _resolve_outlet_id(conn, outlet_name)
        )
    )
    if outlet_id is not None and source != "shop-account":
        outlet_name = conn.execute(
            "SELECT name FROM outlets WHERE id = ?", (outlet_id,)
        ).fetchone()["name"]
    rep = conn.execute(
        "SELECT id FROM sales_reps WHERE code || ' (' || name || ')' = ? AND active = 1",
        (rep_name,),
    ).fetchone()
    rep_id = rep["id"] if rep else None
    sales_team = ""
    route_way = ""
    visit_date = None
    if source in {"shop-account", "messenger"}:
        way_assignment = _route_way_order(conn, self_order_area, _way_local_date())
        if way_assignment:
            rep_id = way_assignment["rep_id"]
            rep_name = way_assignment["rep_name"]
            sales_team = way_assignment["team"]
            route_way = way_assignment["way"]
            visit_date = way_assignment["visit_date"]
    conn.execute(
        """
        INSERT INTO orders
            (rep_name, outlet_id, outlet_name, total_retail, total_wholesale,
             invoice_discount, total_due, idempotency_key, source, shop_account_id,
             overstock, sales_team, route_way, visit_date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rep_name, outlet_id, outlet_name, total_retail, total_wholesale,
            invoice_discount, total_due, idempotency_key, source,
            shop_account_id if source == "shop-account" else None,
            int(overstock), sales_team, route_way, visit_date,
        ),
    )

    order_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    if outlet_id is not None:
        conn.execute(
            """
            INSERT INTO outlet_visits (outlet_id, rep_id, rep_name, visit_type, order_id)
            VALUES (?, ?, ?, 'order', ?)
            """,
            (outlet_id, rep_id, rep_name, order_id),
        )

    for item in line_items:
        conn.execute(
            """
            INSERT INTO order_items
                (order_id, product_pk, product_generation, product_id, product_name,
                 unit_retail, unit_wholesale, quantity, line_retail, line_wholesale,
                 selected_tier, unit_price, line_discount, actual_base_snapshot,
                 base_price_snapshot)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                item["product_pk"],
                item["product_generation"],
                item["product_id"],
                item["product_name"],
                item["unit_retail"],
                item["unit_wholesale"],
                item["quantity"],
                item["line_retail"],
                item["line_wholesale"],
                item["selected_tier"],
                item["unit_price"],
                item["line_discount"],
                item["actual_base_snapshot"],
                item["base_price_snapshot"],
            ),
        )

    conn.commit()
    conn.close()

    return order_id, total_retail, total_wholesale


def get_all_orders(date_filter=None):
    """Order list for the admin Orders page, newest first, with item count.
    date_filter: 'YYYY-MM-DD' string to restrict to one day, or None for all."""

    conn = get_db_connection()

    if date_filter:
        rows = conn.execute(
            """
            SELECT o.*, COUNT(oi.id) AS item_count
            FROM orders o
            LEFT JOIN order_items oi ON oi.order_id = o.id
            WHERE date(o.created_at) = ?
            GROUP BY o.id
            ORDER BY o.created_at DESC, o.id DESC
            """,
            (date_filter,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT o.*, COUNT(oi.id) AS item_count
            FROM orders o
            LEFT JOIN order_items oi ON oi.order_id = o.id
            GROUP BY o.id
            ORDER BY o.created_at DESC, o.id DESC
            """
        ).fetchall()

    conn.close()
    return [dict(r) for r in rows]


def get_order_summary(date_filter=None):
    """Aggregate counts for the orders list - total orders, distinct
    outlets, distinct reps, total sales - optionally filtered to one day."""

    conn = get_db_connection()
    where_clause = "WHERE date(created_at) = ?" if date_filter else ""
    params = (date_filter,) if date_filter else ()

    row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS order_count,
            COUNT(DISTINCT outlet_name) AS outlet_count,
            COUNT(DISTINCT rep_name) AS rep_count,
            COALESCE(SUM(total_retail), 0) AS total_retail,
            COALESCE(SUM(total_wholesale), 0) AS total_wholesale
        FROM orders
        {where_clause}
        """,
        params,
    ).fetchone()

    conn.close()
    return dict(row)


def get_orders_by_rep(date_filter=None):
    """Per-rep breakdown: order count, distinct outlets, total sales -
    answers 'how many orders / outlets from which rep', optionally
    filtered to one day."""

    conn = get_db_connection()
    where_clause = "WHERE date(created_at) = ?" if date_filter else ""
    params = (date_filter,) if date_filter else ()

    rows = conn.execute(
        f"""
        SELECT
            rep_name,
            COUNT(*) AS order_count,
            COUNT(DISTINCT outlet_name) AS outlet_count,
            COALESCE(SUM(total_retail), 0) AS total_retail
        FROM orders
        {where_clause}
        GROUP BY rep_name
        ORDER BY total_retail DESC
        """,
        params,
    ).fetchall()

    conn.close()
    return [dict(r) for r in rows]


def get_sales_report(start_date, end_date, rep_name=None):
    """Return date-bounded order, product, and field-visit performance."""
    where = ["date(o.created_at) BETWEEN ? AND ?"]
    params = [start_date, end_date]
    if rep_name:
        where.append("o.rep_name = ?")
        params.append(rep_name)
    where_sql = " AND ".join(where)
    visit_where = ["date(v.visited_at) BETWEEN ? AND ?"]
    visit_params = [start_date, end_date]
    if rep_name:
        visit_where.append("v.rep_name = ?")
        visit_params.append(rep_name)
    visit_where_sql = " AND ".join(visit_where)

    conn = get_db_connection()
    reps = conn.execute(f"""
        SELECT o.rep_name,
               COUNT(*) AS order_count,
               COUNT(DISTINCT CASE
                   WHEN o.outlet_id IS NOT NULL THEN 'outlet:' || o.outlet_id
                   ELSE 'name:' || LOWER(TRIM(COALESCE(o.outlet_name, '')))
               END) AS outlet_count,
               COALESCE(SUM(o.total_retail), 0) AS submitted_sales,
               COALESCE(SUM(CASE WHEN o.status = 'Fulfilled' THEN o.total_retail ELSE 0 END), 0) AS fulfilled_sales,
               COALESCE(SUM(CASE WHEN o.status = 'Fulfilled' THEN 1 ELSE 0 END), 0) AS fulfilled_count,
               COALESCE(SUM(CASE WHEN o.status = 'New' THEN 1 ELSE 0 END), 0) AS pending_count,
               COALESCE(SUM(CASE WHEN o.status = 'Cancelled' THEN 1 ELSE 0 END), 0) AS cancelled_count
        FROM orders o
        WHERE {where_sql}
        GROUP BY o.rep_name
        ORDER BY submitted_sales DESC, o.rep_name COLLATE NOCASE
    """, params).fetchall()
    totals = conn.execute(f"""
        SELECT COUNT(*) AS order_count,
               COUNT(DISTINCT CASE
                   WHEN o.outlet_id IS NOT NULL THEN 'outlet:' || o.outlet_id
                   ELSE 'name:' || LOWER(TRIM(COALESCE(o.outlet_name, '')))
               END) AS outlet_count,
               COALESCE(SUM(o.total_retail), 0) AS submitted_sales,
               COALESCE(SUM(CASE WHEN o.status = 'Fulfilled' THEN o.total_retail ELSE 0 END), 0) AS fulfilled_sales,
               COALESCE(SUM(CASE WHEN o.status = 'Fulfilled' THEN 1 ELSE 0 END), 0) AS fulfilled_count,
               COALESCE(SUM(CASE WHEN o.status = 'New' THEN 1 ELSE 0 END), 0) AS pending_count,
               COALESCE(SUM(CASE WHEN o.status = 'Cancelled' THEN 1 ELSE 0 END), 0) AS cancelled_count
        FROM orders o
        WHERE {where_sql}
    """, params).fetchone()
    products = conn.execute(f"""
        SELECT oi.product_id, oi.product_name,
               COALESCE(SUM(oi.quantity), 0) AS quantity,
               COALESCE(SUM(oi.line_retail), 0) AS sales,
               COUNT(DISTINCT o.id) AS order_count
        FROM orders o
        JOIN order_items oi ON oi.order_id = o.id
        WHERE {where_sql} AND o.status != 'Cancelled'
        GROUP BY oi.product_id, oi.product_name
        ORDER BY sales DESC, oi.product_name COLLATE NOCASE
        LIMIT 100
    """, params).fetchall()
    daily = conn.execute(f"""
        SELECT date(o.created_at) AS day,
               COUNT(*) AS order_count,
               COALESCE(SUM(o.total_retail), 0) AS submitted_sales,
               COALESCE(SUM(CASE WHEN o.status = 'Fulfilled' THEN o.total_retail ELSE 0 END), 0) AS fulfilled_sales
        FROM orders o
        WHERE {where_sql}
        GROUP BY date(o.created_at)
        ORDER BY day
    """, params).fetchall()
    visits = conn.execute(f"""
        SELECT COUNT(*) AS visit_count,
               COUNT(DISTINCT v.outlet_id) AS outlet_count,
               COALESCE(SUM(CASE WHEN v.order_id IS NOT NULL THEN 1 ELSE 0 END), 0)
                   AS order_linked_visit_count
        FROM outlet_visits v
        WHERE {visit_where_sql}
    """, visit_params).fetchone()
    visits_by_rep = conn.execute(f"""
        SELECT v.rep_name,
               COUNT(*) AS visit_count,
               COUNT(DISTINCT v.outlet_id) AS outlet_count,
               COALESCE(SUM(CASE WHEN v.order_id IS NOT NULL THEN 1 ELSE 0 END), 0)
                   AS order_linked_visit_count
        FROM outlet_visits v
        WHERE {visit_where_sql}
        GROUP BY v.rep_name
        ORDER BY visit_count DESC, v.rep_name COLLATE NOCASE
    """, visit_params).fetchall()
    visits_by_type = conn.execute(f"""
        SELECT COALESCE(NULLIF(TRIM(v.visit_type), ''), 'general') AS visit_type,
               COUNT(*) AS visit_count,
               COUNT(DISTINCT v.outlet_id) AS outlet_count
        FROM outlet_visits v
        WHERE {visit_where_sql}
        GROUP BY COALESCE(NULLIF(TRIM(v.visit_type), ''), 'general')
        ORDER BY visit_count DESC, visit_type COLLATE NOCASE
    """, visit_params).fetchall()
    daily_visits = conn.execute(f"""
        SELECT date(v.visited_at) AS day,
               COUNT(*) AS visit_count,
               COUNT(DISTINCT v.outlet_id) AS outlet_count
        FROM outlet_visits v
        WHERE {visit_where_sql}
        GROUP BY date(v.visited_at)
        ORDER BY day
    """, visit_params).fetchall()
    conn.close()
    return {
        "totals": dict(totals),
        "reps": [dict(row) for row in reps],
        "products": [dict(row) for row in products],
        "daily": [dict(row) for row in daily],
        "visits": dict(visits),
        "visits_by_rep": [dict(row) for row in visits_by_rep],
        "visits_by_type": [dict(row) for row in visits_by_type],
        "daily_visits": [dict(row) for row in daily_visits],
    }


def get_sales_report_rep_names():
    conn = get_db_connection()
    try:
        rows = conn.execute("""
            SELECT rep_name FROM orders
            WHERE TRIM(COALESCE(rep_name, '')) != ''
            UNION
            SELECT rep_name FROM outlet_visits
            WHERE TRIM(COALESCE(rep_name, '')) != ''
            ORDER BY rep_name COLLATE NOCASE
        """).fetchall()
        return [row["rep_name"] for row in rows]
    finally:
        conn.close()


def _validate_operating_expense(
    spent_on, category, amount, note="", *, actor="", payment_method="cash"
):
    try:
        parsed_date = date.fromisoformat(str(spent_on))
    except (TypeError, ValueError):
        raise ValueError("Expense date must use YYYY-MM-DD format.") from None
    if parsed_date.isoformat() != spent_on:
        raise ValueError("Expense date must use YYYY-MM-DD format.")
    if parsed_date > date.today():
        raise ValueError("Expense date cannot be in the future.")
    category = str(category or "").strip()
    if not category or len(category) > 120:
        raise ValueError("Expense category is required and must be 120 characters or fewer.")
    payment_method = str(payment_method or "cash").strip().lower()
    if payment_method not in {"cash", "digital", "bank", "other"}:
        raise ValueError("Choose a valid expense payment method.")
    amount = _validated_stock_number(
        amount, field_name="Expense amount", allow_zero=False
    )
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    if len(note) > 500 or len(actor) > 120:
        raise ValueError("Expense details are too long.")
    return parsed_date.isoformat(), category, amount, note, actor, payment_method


def add_operating_expense(
    spent_on,
    category,
    amount,
    note="",
    *,
    actor="",
    payment_method="cash",
    denomination_json=None,
):
    spent_on, category, amount, note, actor, payment_method = (
        _validate_operating_expense(
            spent_on,
            category,
            amount,
            note,
            actor=actor,
            payment_method=payment_method,
        )
    )
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO operating_expenses
                (spent_on, category, amount, payment_method, note,
                 denomination_json, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                spent_on,
                category,
                amount,
                payment_method,
                note,
                denomination_json,
                actor,
            ),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_operating_expense(expense_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT * FROM operating_expenses WHERE id = ?",
            (int(expense_id),),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["denomination_counts"] = _parse_expense_denominations(
            result.get("denomination_json")
        )
        return result
    finally:
        conn.close()


def get_operating_expense_categories():
    conn = get_db_connection()
    try:
        return [
            row["category"]
            for row in conn.execute(
                """
                SELECT DISTINCT category
                FROM operating_expenses
                WHERE TRIM(category) != ''
                ORDER BY category COLLATE NOCASE
                """
            ).fetchall()
        ]
    finally:
        conn.close()


def _parse_expense_denominations(value):
    if not value:
        return {}
    counts = json.loads(value)
    if not isinstance(counts, dict):
        raise ValueError("Stored expense denomination data is invalid.")
    return counts


def update_operating_expense(
    expense_id,
    spent_on,
    category,
    amount,
    note="",
    *,
    actor="",
    payment_method="cash",
    denomination_json=None,
):
    values = _validate_operating_expense(
        spent_on,
        category,
        amount,
        note,
        actor=actor,
        payment_method=payment_method,
    )
    spent_on, category, amount, note, actor, payment_method = values
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM operating_expenses WHERE id = ?",
            (int(expense_id),),
        ).fetchone()
        if existing is None:
            conn.rollback()
            return False
        conn.execute(
            """
            UPDATE operating_expenses
            SET spent_on = ?, category = ?, amount = ?, payment_method = ?,
                note = ?, denomination_json = ?
            WHERE id = ?
            """,
            (
                spent_on,
                category,
                amount,
                payment_method,
                note,
                denomination_json,
                expense_id,
            ),
        )
        conn.execute(
            """
            INSERT INTO finance_audit_log(actor, event_type, details)
            VALUES (?, 'expense_edit', ?)
            """,
            (
                actor,
                (
                    f"Expense {expense_id} changed from "
                    f"{existing['category']} {float(existing['amount']):.2f} Ks "
                    f"({existing['spent_on']}) to {category} {amount:.2f} Ks "
                    f"({spent_on})."
                )[:500],
            ),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_operating_expense(expense_id, *, actor=""):
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Expense details are too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM operating_expenses WHERE id = ?",
            (int(expense_id),),
        ).fetchone()
        if existing is None:
            conn.rollback()
            return None
        conn.execute(
            "DELETE FROM operating_expenses WHERE id = ?",
            (expense_id,),
        )
        conn.execute(
            """
            INSERT INTO finance_audit_log(actor, event_type, details)
            VALUES (?, 'expense_delete', ?)
            """,
            (
                actor,
                (
                    f"Expense {expense_id} deleted: {existing['category']} "
                    f"{float(existing['amount']):.2f} Ks ({existing['spent_on']})."
                )[:500],
            ),
        )
        conn.commit()
        return dict(existing)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_team_announcement(title, body, *, actor=""):
    title = str(title or "").strip()
    body = str(body or "").strip()
    actor = str(actor or "").strip()
    if not title or not body:
        raise ValueError("Announcement title and message are required.")
    if len(title) > 200 or len(body) > 5000 or len(actor) > 120:
        raise ValueError("Announcement details are too long.")
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """
            INSERT INTO team_announcements (title, body, created_by)
            VALUES (?, ?, ?)
            """,
            (title, body, actor),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_team_announcements(limit=100):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, title, body, pinned, created_by, created_at
            FROM team_announcements
            ORDER BY pinned DESC, id DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 200)),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_team_announcement_unread_count(staff_user_id):
    try:
        staff_user_id = int(staff_user_id)
    except (TypeError, ValueError):
        raise ValueError("A valid staff account is required.") from None
    conn = get_db_connection()
    try:
        return conn.execute(
            """
            SELECT COUNT(*)
            FROM team_announcements announcements
            WHERE NOT EXISTS (
                SELECT 1 FROM team_announcement_reads reads
                WHERE reads.staff_user_id = ?
                  AND reads.announcement_id = announcements.id
            )
            """,
            (staff_user_id,),
        ).fetchone()[0]
    finally:
        conn.close()


def mark_team_announcements_read(staff_user_id):
    try:
        staff_user_id = int(staff_user_id)
    except (TypeError, ValueError):
        raise ValueError("A valid staff account is required.") from None
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM staff_users WHERE id = ? AND active = 1",
            (staff_user_id,),
        ).fetchone() is None:
            raise ValueError("A valid active staff account is required.")
        conn.execute(
            """
            INSERT OR IGNORE INTO team_announcement_reads
                (staff_user_id, announcement_id)
            SELECT ?, id FROM team_announcements
            """,
            (staff_user_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_team_announcements_for_staff(staff_user_id, limit=100):
    try:
        staff_user_id = int(staff_user_id)
    except (TypeError, ValueError):
        raise ValueError("A valid staff account is required.") from None
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT announcements.id, announcements.title, announcements.body,
                   announcements.pinned, announcements.created_by,
                   announcements.created_at, reads.read_at
            FROM team_announcements announcements
            LEFT JOIN team_announcement_reads reads
              ON reads.announcement_id = announcements.id
             AND reads.staff_user_id = ?
            ORDER BY announcements.pinned DESC, announcements.id DESC
            LIMIT ?
            """,
            (staff_user_id, max(1, min(int(limit), 200))),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def set_team_announcement_pinned(announcement_id, pinned):
    if not isinstance(pinned, bool):
        raise ValueError("Choose a valid announcement state.")
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "UPDATE team_announcements SET pinned = ? WHERE id = ?",
            (int(pinned), announcement_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Announcement not found.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_team_announcement(announcement_id):
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM team_announcements WHERE id = ?", (announcement_id,)
        )
        if cursor.rowcount == 0:
            raise ValueError("Announcement not found.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_chat_reps():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, code, name FROM sales_reps
            WHERE active = 1 AND mobile_username IS NOT NULL
              AND mobile_username != '' AND mobile_password_hash IS NOT NULL
            ORDER BY name COLLATE NOCASE
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def create_chat_group(name, rep_ids, *, actor=""):
    name = str(name or "").strip()
    actor = str(actor or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Enter a group name of 1–120 characters.")
    if len(actor) > 120:
        raise ValueError("Group creator name is too long.")
    if not isinstance(rep_ids, (list, tuple)) or not rep_ids or len(rep_ids) > 100:
        raise ValueError("Select at least one signed-in sales rep.")
    try:
        rep_ids = [int(rep_id) for rep_id in rep_ids]
    except (TypeError, ValueError):
        raise ValueError("Choose valid sales reps.") from None
    if any(rep_id < 1 for rep_id in rep_ids) or len(set(rep_ids)) != len(rep_ids):
        raise ValueError("Choose valid sales reps.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        eligible = conn.execute(
            f"""
            SELECT id FROM sales_reps
            WHERE active = 1 AND mobile_username IS NOT NULL
              AND mobile_username != '' AND mobile_password_hash IS NOT NULL
              AND id IN ({','.join('?' for _ in rep_ids)})
            """,
            rep_ids,
        ).fetchall()
        if len(eligible) != len(rep_ids):
            raise ValueError("Every group member must have active mobile sign-in.")
        group_id = conn.execute(
            "INSERT INTO chat_groups (name, created_by) VALUES (?, ?)",
            (name, actor),
        ).lastrowid
        conn.executemany(
            """
            INSERT INTO chat_group_members (group_id, rep_id, added_by)
            VALUES (?, ?, ?)
            """,
            [(group_id, rep_id, actor) for rep_id in rep_ids],
        )
        conn.commit()
        return group_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_chat_groups():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT g.id, g.name, g.created_by, g.created_at,
                   COUNT(DISTINCT m.rep_id) AS member_count,
                   MAX(msg.id) AS latest_message_id,
                   MAX(msg.created_at) AS latest_message_at
            FROM chat_groups g
            LEFT JOIN chat_group_members m ON m.group_id = g.id
            LEFT JOIN chat_messages msg ON msg.group_id = g.id
            GROUP BY g.id
            ORDER BY COALESCE(MAX(msg.id), 0) DESC, g.id DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_chat_group(group_id):
    conn = get_db_connection()
    try:
        group = conn.execute(
            "SELECT id, name, created_by, created_at FROM chat_groups WHERE id = ?",
            (group_id,),
        ).fetchone()
        if group is None:
            return None, [], []
        members = conn.execute(
            """
            SELECT r.id, r.code, r.name
            FROM chat_group_members m
            JOIN sales_reps r ON r.id = m.rep_id
            WHERE m.group_id = ?
            ORDER BY r.name COLLATE NOCASE
            """,
            (group_id,),
        ).fetchall()
        messages = conn.execute(
            """
            SELECT id, sender_name, body, created_at
            FROM chat_messages
            WHERE group_id = ?
            ORDER BY id DESC LIMIT 200
            """,
            (group_id,),
        ).fetchall()
        return (
            dict(group),
            [dict(row) for row in members],
            [dict(row) for row in reversed(messages)],
        )
    finally:
        conn.close()


def add_chat_group_member(group_id, rep_id, *, actor=""):
    actor = str(actor or "").strip()
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM chat_groups WHERE id = ?", (group_id,)
        ).fetchone():
            raise ValueError("Chat group not found.")
        rep = conn.execute(
            """
            SELECT id FROM sales_reps
            WHERE id = ? AND active = 1 AND mobile_username IS NOT NULL
              AND mobile_username != '' AND mobile_password_hash IS NOT NULL
            """,
            (rep_id,),
        ).fetchone()
        if rep is None:
            raise ValueError("Choose an active rep with mobile sign-in.")
        try:
            conn.execute(
                """
                INSERT INTO chat_group_members (group_id, rep_id, added_by)
                VALUES (?, ?, ?)
                """,
                (group_id, rep_id, actor),
            )
        except sqlite3.IntegrityError:
            raise ValueError("That rep is already a group member.") from None
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def remove_chat_group_member(group_id, rep_id):
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM chat_group_members WHERE group_id = ? AND rep_id = ?",
            (group_id, rep_id),
        )
        if cursor.rowcount == 0:
            raise ValueError("Group membership not found.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_chat_message(group_id, body, *, actor="Admin", rep_id=None, client_message_id=None):
    body = str(body or "").strip()
    actor = str(actor or "").strip()
    if not body or len(body) > 2000:
        raise ValueError("Chat messages must contain 1–2,000 characters.")
    if rep_id is not None:
        if not client_message_id or len(str(client_message_id)) > 64:
            raise ValueError("A valid client message ID is required.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if rep_id is not None:
            membership = conn.execute(
                """
                SELECT 1 FROM chat_group_members
                WHERE group_id = ? AND rep_id = ?
                """,
                (group_id, rep_id),
            ).fetchone()
            if membership is None:
                raise ValueError("You are not a member of this chat group.")
            prior = conn.execute(
                """
                SELECT id, group_id FROM chat_messages
                WHERE rep_id = ? AND client_message_id = ?
                """,
                (rep_id, client_message_id),
            ).fetchone()
            if prior:
                if prior["group_id"] != group_id:
                    raise ValueError("Message ID has already been used in another group.")
                conn.commit()
                return {"message_id": prior["id"], "already_sent": True}
            sender = conn.execute(
                "SELECT name FROM sales_reps WHERE id = ? AND active = 1",
                (rep_id,),
            ).fetchone()
            if sender is None:
                raise ValueError("Active sales rep not found.")
            actor = sender["name"]
        elif not conn.execute(
            "SELECT 1 FROM chat_groups WHERE id = ?", (group_id,)
        ).fetchone():
            raise ValueError("Chat group not found.")
        cursor = conn.execute(
            """
            INSERT INTO chat_messages
                (group_id, rep_id, client_message_id, sender_name, body)
            VALUES (?, ?, ?, ?, ?)
            """,
            (group_id, rep_id, client_message_id, actor or "Admin", body),
        )
        conn.commit()
        return {"message_id": cursor.lastrowid, "already_sent": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_mobile_chat_groups(rep_id):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT g.id, g.name, MAX(msg.id) AS latest_message_id,
                   MAX(msg.created_at) AS latest_message_at
            FROM chat_group_members m
            JOIN chat_groups g ON g.id = m.group_id
            LEFT JOIN chat_messages msg ON msg.group_id = g.id
            WHERE m.rep_id = ?
            GROUP BY g.id
            ORDER BY COALESCE(MAX(msg.id), 0) DESC, g.id
            """,
            (rep_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_mobile_chat_messages(rep_id, group_id, after_id=0, limit=100):
    conn = get_db_connection()
    try:
        if not conn.execute(
            """
            SELECT 1 FROM chat_group_members
            WHERE group_id = ? AND rep_id = ?
            """,
            (group_id, rep_id),
        ).fetchone():
            raise ValueError("You are not a member of this chat group.")
        rows = conn.execute(
            """
            SELECT id, sender_name, body, created_at
            FROM chat_messages
            WHERE group_id = ? AND id > ?
            ORDER BY id LIMIT ?
            """,
            (group_id, after_id, max(1, min(int(limit), 200))),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _validated_attendance_date(work_date):
    try:
        parsed_date = date.fromisoformat(str(work_date))
    except (TypeError, ValueError):
        raise ValueError("Attendance date must use YYYY-MM-DD format.") from None
    if parsed_date.isoformat() != work_date:
        raise ValueError("Attendance date must use YYYY-MM-DD format.")
    return parsed_date.isoformat()


def _attendance_settings(conn):
    rows = {
        row["setting_key"]: row["setting_value"]
        for row in conn.execute(
            """
            SELECT setting_key, setting_value FROM business_settings
            WHERE setting_key IN ('attendance_start', 'attendance_end')
            """
        ).fetchall()
    }
    start = rows.get("attendance_start", "08:30")
    end = rows.get("attendance_end", "17:30")
    if (
        not re.fullmatch(r"\d{2}:\d{2}", start)
        or not re.fullmatch(r"\d{2}:\d{2}", end)
    ):
        raise ValueError("Saved attendance hours are invalid; update them in settings.")
    try:
        start_time = datetime.strptime(start, "%H:%M").time()
        end_time = datetime.strptime(end, "%H:%M").time()
    except ValueError:
        raise ValueError(
            "Saved attendance hours are invalid; update them in settings."
        ) from None
    if end_time <= start_time:
        raise ValueError("Saved attendance hours are invalid; update them in settings.")
    return {"start": start, "end": end}


def get_attendance_settings():
    conn = get_db_connection()
    try:
        return _attendance_settings(conn)
    finally:
        conn.close()


def save_attendance_settings(start, end, *, actor=""):
    start = str(start or "").strip()
    end = str(end or "").strip()
    if not re.fullmatch(r"\d{2}:\d{2}", start) or not re.fullmatch(
        r"\d{2}:\d{2}", end
    ):
        raise ValueError("Use 24-hour HH:MM format for office hours.")
    try:
        start_time = datetime.strptime(start, "%H:%M").time()
        end_time = datetime.strptime(end, "%H:%M").time()
    except ValueError:
        raise ValueError("Enter valid office hours.") from None
    if end_time <= start_time:
        raise ValueError("Office end time must be later than the start time.")
    conn = get_db_connection()
    try:
        with conn:
            for key, value in (
                ("attendance_start", start),
                ("attendance_end", end),
            ):
                conn.execute(
                    """
                    INSERT INTO business_settings
                        (setting_key, setting_value, updated_by)
                    VALUES (?, ?, ?)
                    ON CONFLICT(setting_key) DO UPDATE SET
                        setting_value=excluded.setting_value,
                        updated_by=excluded.updated_by,
                        updated_at=CURRENT_TIMESTAMP
                    """,
                    (key, value, str(actor or "")[:120]),
                )
    finally:
        conn.close()


def get_rep_attendance_holidays():
    conn = get_db_connection()
    try:
        return [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, work_date, name, created_by, created_at
                FROM rep_attendance_holidays
                ORDER BY work_date, id
                """
            ).fetchall()
        ]
    finally:
        conn.close()


def get_rep_attendance_holiday(work_date):
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id, work_date, name FROM rep_attendance_holidays WHERE work_date=?",
            (work_date,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def add_rep_attendance_holiday(work_date, name, *, actor=""):
    work_date = _validated_attendance_date(work_date)
    name = str(name or "").strip()
    if not name:
        raise ValueError("Holiday name is required.")
    if len(name) > 120:
        raise ValueError("Holiday name must be 120 characters or fewer.")
    conn = get_db_connection()
    try:
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO rep_attendance_holidays
                        (work_date, name, created_by)
                    VALUES (?, ?, ?)
                    """,
                    (work_date, name, str(actor or "")[:120]),
                )
        except sqlite3.IntegrityError:
            raise ValueError("A holiday is already recorded for that date.") from None
    finally:
        conn.close()


def delete_rep_attendance_holiday(holiday_id):
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.execute(
                "DELETE FROM rep_attendance_holidays WHERE id=?", (holiday_id,)
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


def get_rep_attendance_notes(work_date):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT n.*, r.code, r.name AS rep_name
            FROM rep_attendance_notes n
            JOIN sales_reps r ON r.id=n.rep_id
            WHERE n.work_date=?
            ORDER BY r.name COLLATE NOCASE, n.id
            """,
            (work_date,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def add_rep_attendance_note(rep_id, work_date, note, *, actor=""):
    work_date = _validated_attendance_date(work_date)
    note = str(note or "").strip()
    if not note:
        raise ValueError("Attendance note is required.")
    if len(note) > 500:
        raise ValueError("Attendance note must be 500 characters or fewer.")
    conn = get_db_connection()
    try:
        rep = conn.execute(
            "SELECT id FROM sales_reps WHERE id=?", (rep_id,)
        ).fetchone()
        if rep is None:
            raise ValueError("Choose a valid sales rep.")
        with conn:
            conn.execute(
                """
                INSERT INTO rep_attendance_notes
                    (rep_id, work_date, note, created_by)
                VALUES (?, ?, ?, ?)
                """,
                (rep_id, work_date, note, str(actor or "")[:120]),
            )
    finally:
        conn.close()


def update_rep_attendance_note(note_id, note):
    note = str(note or "").strip()
    if not note:
        raise ValueError("Attendance note is required.")
    if len(note) > 500:
        raise ValueError("Attendance note must be 500 characters or fewer.")
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.execute(
                """
                UPDATE rep_attendance_notes
                SET note=?, updated_at=CURRENT_TIMESTAMP WHERE id=?
                """,
                (note, note_id),
            )
            if cursor.rowcount == 0:
                raise ValueError("Attendance note not found.")
    finally:
        conn.close()


def delete_rep_attendance_note(note_id):
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.execute(
                "DELETE FROM rep_attendance_notes WHERE id=?", (note_id,)
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


def record_rep_attendance(rep_id, work_date):
    work_date = _validated_attendance_date(work_date)
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rep = conn.execute(
            "SELECT id, active FROM sales_reps WHERE id = ?", (rep_id,)
        ).fetchone()
        if rep is None or not rep["active"]:
            raise ValueError("Active sales rep not found.")
        holiday = conn.execute(
            "SELECT name FROM rep_attendance_holidays WHERE work_date=?",
            (work_date,),
        ).fetchone()
        if holiday:
            raise ValueError(f"Check-in is unavailable on {holiday['name']}.")
        existing = conn.execute(
            """
            SELECT id, work_date, checked_in_at, is_late, minutes_late
            FROM rep_attendance
            WHERE rep_id = ? AND work_date = ?
            """,
            (rep_id, work_date),
        ).fetchone()
        if existing:
            conn.commit()
            return {**dict(existing), "already_checked_in": True}
        now = datetime.now()
        office_hours = _attendance_settings(conn)
        start_hour, start_minute = map(int, office_hours["start"].split(":"))
        start_minutes = start_hour * 60 + start_minute
        current_minutes = now.hour * 60 + now.minute
        minutes_late = max(0, current_minutes - start_minutes)
        cursor = conn.execute(
            """
            INSERT INTO rep_attendance
                (rep_id, work_date, is_late, minutes_late)
            VALUES (?, ?, ?, ?)
            """,
            (rep_id, work_date, int(minutes_late > 0), minutes_late),
        )
        row = conn.execute(
            """
            SELECT id, work_date, checked_in_at, is_late, minutes_late
            FROM rep_attendance
            WHERE id = ?
            """,
            (cursor.lastrowid,),
        ).fetchone()
        conn.commit()
        return {**dict(row), "already_checked_in": False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_rep_attendance_record(rep_id, work_date):
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT id, work_date, checked_in_at, is_late, minutes_late
            FROM rep_attendance WHERE rep_id = ? AND work_date = ?
            """,
            (rep_id, work_date),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_rep_attendance_roster(work_date):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT r.id AS rep_id, r.code, r.name, r.active,
                   a.checked_in_at, a.is_late, a.minutes_late
            FROM sales_reps r
            LEFT JOIN rep_attendance a
              ON a.rep_id = r.id AND a.work_date = ?
            WHERE r.active = 1
            ORDER BY r.name COLLATE NOCASE
            """,
            (work_date,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_daily_snapshot_data(date_str, *, location_ids=None):
    """Return date activity and current operational state for a workbook export."""
    scope = None if location_ids is None else sorted({int(item) for item in location_ids})
    conn = get_db_connection()
    try:
        conn.execute("BEGIN")

        def order_scope(alias="o"):
            if scope is None:
                return "", []
            if not scope:
                return " AND 0", []
            placeholders = ",".join("?" for _ in scope)
            return (
                f"""
                AND EXISTS (
                    SELECT 1 FROM delivery_assignments scope_da
                    WHERE scope_da.order_id = {alias}.id
                      AND scope_da.stock_location_id IN ({placeholders})
                )
                """,
                list(scope),
            )

        order_clause, order_params = order_scope()
        orders = conn.execute(
            f"""
            SELECT o.id, o.created_at, o.rep_name, o.outlet_name, o.status,
                   o.total_retail, o.total_due, o.source
            FROM orders o
            WHERE date(o.created_at) = ? {order_clause}
            ORDER BY o.id
            """,
            [date_str, *order_params],
        ).fetchall()
        order_ids = [row["id"] for row in orders]
        order_lines = []
        if order_ids:
            placeholders = ",".join("?" for _ in order_ids)
            rows = conn.execute(
                f"""
                SELECT oi.order_id, oi.product_id, oi.product_name,
                       oi.quantity, oi.unit_price, oi.line_discount
                FROM order_items oi
                WHERE oi.order_id IN ({placeholders})
                ORDER BY oi.order_id, oi.id
                """,
                order_ids,
            ).fetchall()
            lines_by_order = {}
            for row in rows:
                lines_by_order.setdefault(row["order_id"], []).append(row)
            for order in orders:
                lines = lines_by_order.get(order["id"], [])
                if not lines:
                    order_lines.append([
                        order["id"], order["created_at"], order["rep_name"],
                        order["outlet_name"], "", "", "", "", order["total_retail"],
                        order["total_due"], order["status"], order["source"],
                    ])
                for line in lines:
                    order_lines.append([
                        order["id"], order["created_at"], order["rep_name"],
                        order["outlet_name"], line["product_name"], line["product_id"],
                        line["quantity"], line["unit_price"],
                        (float(line["quantity"] or 0) * float(line["unit_price"] or 0)
                         - float(line["line_discount"] or 0)),
                        order["total_due"], order["status"], order["source"],
                    ])

        attempt_clause = ""
        attempt_params = []
        if scope is not None:
            if scope:
                placeholders = ",".join("?" for _ in scope)
                attempt_clause = f" AND a.stock_location_id IN ({placeholders})"
                attempt_params = list(scope)
            else:
                attempt_clause = " AND 0"
        deliveries = conn.execute(
            f"""
            SELECT a.id, a.order_id, a.created_at, a.result, a.failure_reason,
                   a.note, a.rep_id, a.latitude, a.longitude,
                   o.outlet_name, r.name AS rep_name,
                   oi.product_name, dai.quantity
            FROM delivery_attempts a
            LEFT JOIN orders o ON o.id = a.order_id
            LEFT JOIN sales_reps r ON r.id = a.rep_id
            LEFT JOIN delivery_attempt_items dai ON dai.attempt_id = a.id
            LEFT JOIN order_items oi ON oi.id = dai.order_item_id
            WHERE date(a.created_at) = ? {attempt_clause}
            ORDER BY a.id, dai.id
            """,
            [date_str, *attempt_params],
        ).fetchall()

        payment_clause, payment_params = order_scope("o")
        payments = [
            dict(row)
            for row in conn.execute(
            f"""
            SELECT p.paid_on, o.id AS order_id, o.outlet_name, p.amount,
                   p.method, p.reference, p.created_by
            FROM order_payments p
            JOIN orders o ON o.id = p.order_id
            WHERE p.paid_on = ? {payment_clause}
            ORDER BY p.id
            """,
            [date_str, *payment_params],
            ).fetchall()
        ]
        supplier_payment_clause = ""
        supplier_payment_params = []
        if scope is not None:
            if scope:
                placeholders = ",".join("?" for _ in scope)
                supplier_payment_clause = (
                    f" AND po.location_id IN ({placeholders})"
                )
                supplier_payment_params = list(scope)
            else:
                supplier_payment_clause = " AND 0"
        supplier_payments = conn.execute(
            f"""
            SELECT sp.payment_date AS paid_on,
                   'Settlement ' || s.settlement_code AS order_id,
                   po.supplier AS outlet_name, sp.amount_ks AS amount,
                   sp.method, sp.reference, sp.paid_by AS created_by
            FROM supplier_settlement_payments sp
            JOIN supplier_settlements s ON s.id = sp.settlement_id
            JOIN purchase_orders po ON po.id = s.purchase_order_id
            WHERE sp.payment_date = ? {supplier_payment_clause}
            ORDER BY sp.id
            """,
            [date_str, *supplier_payment_params],
        ).fetchall()
        payments.extend(dict(row) for row in supplier_payments)
        purchase_prepayments = conn.execute(
            f"""
            SELECT pp.payment_date AS paid_on,
                   'Prepayment ' || po.order_code AS order_id,
                   po.supplier AS outlet_name, pp.amount_ks AS amount,
                   pp.method, pp.reference, pp.paid_by AS created_by
            FROM purchase_order_prepayments pp
            JOIN purchase_orders po ON po.id = pp.purchase_order_id
            WHERE pp.payment_date = ?
              AND pp.settlement_payment_id IS NULL
              {supplier_payment_clause}
            ORDER BY pp.id
            """,
            [date_str, *supplier_payment_params],
        ).fetchall()
        payments.extend(dict(row) for row in purchase_prepayments)
        payments.sort(key=lambda row: (row.get("paid_on") or "", row.get("order_id") or ""))

        receipt_clause = ""
        receipt_params = []
        if scope is not None:
            if scope:
                placeholders = ",".join("?" for _ in scope)
                receipt_clause = f" AND b.stock_location_id IN ({placeholders})"
                receipt_params = list(scope)
            else:
                receipt_clause = " AND 0"
        receipts = conn.execute(
            f"""
            SELECT b.received_at, p.order_code, p.supplier, p.invoice_number,
                   i.product_name, i.product_id, b.quantity, b.expiry_date,
                   l.name AS location_name
            FROM purchase_receipt_batches b
            JOIN purchase_orders p ON p.id = b.purchase_order_id
            JOIN purchase_order_items i ON i.id = b.purchase_order_item_id
            LEFT JOIN stock_locations l ON l.id = b.stock_location_id
            WHERE date(b.received_at) = ? {receipt_clause}
            ORDER BY b.id
            """,
            [date_str, *receipt_params],
        ).fetchall()

        stock_params = []
        stock_clause = ""
        if scope is not None:
            if scope:
                placeholders = ",".join("?" for _ in scope)
                stock_clause = f" AND b.location_id IN ({placeholders})"
                stock_params = list(scope)
            else:
                stock_clause = " AND 0"
        stock = conn.execute(
            f"""
            SELECT l.name AS location_name, p.product_id, p.product_name,
                   p.unit, b.quantity, b.updated_at
            FROM stock_balances b
            JOIN products p ON p.id = b.product_pk
            JOIN stock_locations l ON l.id = b.location_id
            WHERE 1 = 1 {stock_clause}
            ORDER BY l.name, p.product_name COLLATE NOCASE
            """,
            stock_params,
        ).fetchall()

        request_clause = ""
        request_params = []
        if scope is not None:
            if scope:
                placeholders = ",".join("?" for _ in scope)
                request_clause = f"""
                AND EXISTS (
                    SELECT 1 FROM purchase_orders scoped_po
                    WHERE scoped_po.request_id = r.id
                      AND scoped_po.location_id IN ({placeholders})
                )
                """
                request_params = list(scope)
            else:
                request_clause = " AND 0"
        requests = conn.execute(
            f"""
            SELECT r.request_code, r.supplier, r.kind, r.status, r.created_by,
                   i.product_name, i.product_id, i.quantity
            FROM purchase_requests r
            LEFT JOIN purchase_request_lines i ON i.request_id = r.id
            WHERE r.status IN ('open', 'partial') {request_clause}
            ORDER BY r.id, i.id
            """,
            request_params,
        ).fetchall()

        expenses = []
        if scope is None:
            expenses = conn.execute(
                """
                SELECT spent_on, category, amount, payment_method, note, created_by
                FROM operating_expenses
                WHERE spent_on = ? ORDER BY id
                """,
                (date_str,),
            ).fetchall()

        outstanding_clause, outstanding_params = order_scope("o")
        outstanding = conn.execute(
            f"""
            SELECT o.id, o.outlet_name, o.created_at, o.status, o.total_due,
                   COALESCE(SUM(p.amount), 0) AS paid
            FROM orders o
            LEFT JOIN order_payments p ON p.order_id = o.id
            WHERE o.status != 'Cancelled' {outstanding_clause}
            GROUP BY o.id
            HAVING o.status = 'New' OR o.total_due - COALESCE(SUM(p.amount), 0) > 0.005
            ORDER BY o.created_at, o.id
            """,
            outstanding_params,
        ).fetchall()

        return {
            "orders": order_lines,
            "deliveries": [
                {
                    **dict(row),
                    "gps_captured": (
                        "Yes"
                        if row["latitude"] is not None or row["longitude"] is not None
                        else "No"
                    ),
                }
                for row in deliveries
            ],
            "payments": [dict(row) for row in payments],
            "receipts": [dict(row) for row in receipts],
            "stock": [dict(row) for row in stock],
            "requests": [dict(row) for row in requests],
            "expenses": [dict(row) for row in expenses],
            "outstanding": [
                {
                    **dict(row),
                    "balance": max(
                        0.0, float(row["total_due"] or 0) - float(row["paid"] or 0)
                    ),
                }
                for row in outstanding
            ],
        }
    finally:
        conn.close()


def get_finance_report(start_date, end_date):
    conn = get_db_connection()
    try:
        sales_rows = conn.execute(
            """
            SELECT oi.product_id, oi.product_name, oi.unit_retail,
                   p.actual_base, COALESCE(p.risk_pct, 0) AS risk_pct,
                   CASE
                       WHEN EXISTS (
                           SELECT 1 FROM delivery_attempt_items dai
                           JOIN delivery_attempts da ON da.id = dai.attempt_id
                           WHERE dai.order_item_id = oi.id AND da.result = 'delivered'
                       ) THEN (
                           SELECT COALESCE(SUM(dai.quantity), 0)
                           FROM delivery_attempt_items dai
                           JOIN delivery_attempts da ON da.id = dai.attempt_id
                           WHERE dai.order_item_id = oi.id AND da.result = 'delivered'
                       )
                       WHEN o.status = 'Fulfilled' THEN oi.quantity
                       ELSE 0
                   END AS sold_quantity
            FROM orders o
            JOIN order_items oi ON oi.order_id = o.id
            LEFT JOIN products p
              ON p.id = oi.product_pk
             AND p.generation = oi.product_generation
            WHERE date(o.created_at) BETWEEN ? AND ?
              AND o.status != 'Cancelled'
            ORDER BY oi.product_name COLLATE NOCASE
            """,
            (start_date, end_date),
        ).fetchall()
        expense_rows = conn.execute(
            """
            SELECT * FROM operating_expenses
            WHERE spent_on BETWEEN ? AND ?
            ORDER BY spent_on DESC, id DESC
            """,
            (start_date, end_date),
        ).fetchall()
        expense_rows = [
            {
                **dict(row),
                "denomination_counts": _parse_expense_denominations(
                    row["denomination_json"]
                ),
            }
            for row in expense_rows
        ]
        expense_total = sum(float(row["amount"]) for row in expense_rows)
        total_sales = 0.0
        cost_covered_sales = 0.0
        estimated_cost = 0.0
        missing_cost_sales = 0.0
        sold_products = []
        for row in sales_rows:
            quantity = float(row["sold_quantity"] or 0)
            if quantity <= 0:
                continue
            sales = quantity * float(row["unit_retail"] or 0)
            total_sales += sales
            if row["actual_base"] is None:
                missing_cost_sales += sales
                continue
            unit_cost = float(row["actual_base"]) * (
                1 + float(row["risk_pct"] or 0) / 100
            )
            cost = quantity * unit_cost
            cost_covered_sales += sales
            estimated_cost += cost
            sold_products.append({
                "product_id": row["product_id"],
                "product_name": row["product_name"],
                "quantity": quantity,
                "sales": sales,
                "estimated_cost": cost,
                "estimated_margin": sales - cost,
            })
        estimated_margin = cost_covered_sales - estimated_cost
        return {
            "total_sales": total_sales,
            "cost_covered_sales": cost_covered_sales,
            "missing_cost_sales": missing_cost_sales,
            "estimated_cost": estimated_cost,
            "estimated_margin": estimated_margin,
            "expense_total": expense_total,
            "estimated_after_expenses": estimated_margin - expense_total,
            "products": sold_products,
            "expenses": [dict(row) for row in expense_rows],
        }
    finally:
        conn.close()


def get_profit_report(start_date, end_date, interest_summary=None):
    interest_summary = interest_summary or {"received": 0.0, "paid": 0.0}
    conn = get_db_connection()
    try:
        orders = conn.execute(
            """
            SELECT id, rep_name, total_due
            FROM orders
            WHERE status = 'Fulfilled'
              AND date(created_at) BETWEEN ? AND ?
            ORDER BY id
            """,
            (start_date, end_date),
        ).fetchall()
        sales = sum(float(order["total_due"] or 0) for order in orders)
        sales_count = len(orders)
        order_rep = {
            order["id"]: order["rep_name"] or "Unknown"
            for order in orders
        }
        reps = {}

        def rep_row(name):
            return reps.setdefault(
                name,
                {
                    "name": name,
                    "orders": 0,
                    "sales": 0.0,
                    "cogs_actual": 0.0,
                    "profit_actual": 0.0,
                    "cogs_base": 0.0,
                    "profit_base": 0.0,
                },
            )

        for order in orders:
            row = rep_row(order_rep[order["id"]])
            row["orders"] += 1
            row["sales"] += float(order["total_due"] or 0)

        line_rows = conn.execute(
            """
            SELECT oi.order_id, oi.quantity, oi.actual_base_snapshot,
                   oi.base_price_snapshot, oi.product_pk, oi.product_generation,
                   p.actual_base, p.base_price
            FROM order_items oi
            JOIN orders o ON o.id = oi.order_id
            LEFT JOIN products p
              ON p.id = oi.product_pk
             AND p.generation = COALESCE(oi.product_generation, 1)
            WHERE o.status = 'Fulfilled'
              AND date(o.created_at) BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchall()
        cogs_actual = 0.0
        cogs_base = 0.0
        actual_fallback_lines = 0
        base_fallback_lines = 0
        missing_actual_cost_lines = 0
        for line in line_rows:
            quantity = float(line["quantity"] or 0)
            actual_snapshot = line["actual_base_snapshot"]
            base_snapshot = line["base_price_snapshot"]
            actual_unit = (
                actual_snapshot
                if actual_snapshot is not None
                else line["actual_base"]
            )
            base_unit = (
                base_snapshot
                if base_snapshot is not None
                else line["base_price"]
            )
            if actual_snapshot is None:
                actual_fallback_lines += 1
            if base_snapshot is None:
                base_fallback_lines += 1
            if actual_unit is None:
                missing_actual_cost_lines += 1
                actual_unit = 0
            if base_unit is None:
                base_unit = 0
            actual_cost = quantity * float(actual_unit)
            base_cost = quantity * float(base_unit)
            cogs_actual += actual_cost
            cogs_base += base_cost
            row = rep_row(order_rep[line["order_id"]])
            row["cogs_actual"] += actual_cost
            row["cogs_base"] += base_cost

        checked_returns = conn.execute(
            """
            SELECT id, order_id, product_pk, product_generation,
                   quantity, kind, amount
            FROM product_returns
            WHERE status = 'checked'
              AND date(created_at) BETWEEN ? AND ?
            ORDER BY id
            """,
            (start_date, end_date),
        ).fetchall()
        returned_sales = 0.0
        returned_actual_cost = 0.0
        returned_base_cost = 0.0
        for returned in checked_returns:
            amount = float(returned["amount"] or 0)
            returned_sales += amount
            return_rep = order_rep.get(returned["order_id"])
            if return_rep is None and returned["order_id"] is not None:
                order_owner = conn.execute(
                    "SELECT rep_name FROM orders WHERE id = ?",
                    (returned["order_id"],),
                ).fetchone()
                if order_owner:
                    return_rep = order_owner["rep_name"]
            row = rep_row(return_rep or "Unknown")
            row["sales"] -= amount
            if returned["kind"] != "good":
                continue
            original_line = None
            if returned["order_id"] is not None:
                original_line = conn.execute(
                    """
                    SELECT oi.actual_base_snapshot, oi.base_price_snapshot,
                           p.actual_base, p.base_price
                    FROM order_items oi
                    LEFT JOIN products p
                      ON p.id = oi.product_pk
                     AND p.generation = COALESCE(oi.product_generation, 1)
                    WHERE oi.order_id = ? AND oi.product_pk = ?
                      AND COALESCE(oi.product_generation, 1) = ?
                    ORDER BY oi.id
                    LIMIT 1
                    """,
                    (
                        returned["order_id"],
                        returned["product_pk"],
                        returned["product_generation"],
                    ),
                ).fetchone()
            actual_unit = (
                original_line["actual_base_snapshot"]
                if original_line
                and original_line["actual_base_snapshot"] is not None
                else (original_line["actual_base"] if original_line else None)
            )
            base_unit = (
                original_line["base_price_snapshot"]
                if original_line
                and original_line["base_price_snapshot"] is not None
                else (original_line["base_price"] if original_line else None)
            )
            if original_line is None:
                product = conn.execute(
                    "SELECT actual_base, base_price FROM products WHERE id = ?",
                    (returned["product_pk"],),
                ).fetchone()
                if product:
                    actual_unit = product["actual_base"]
                    base_unit = product["base_price"]
            returned_quantity = float(returned["quantity"] or 0)
            actual_cost = returned_quantity * float(actual_unit or 0)
            base_cost = returned_quantity * float(base_unit or 0)
            returned_actual_cost += actual_cost
            returned_base_cost += base_cost
            row["cogs_actual"] -= actual_cost
            row["cogs_base"] -= base_cost

        sales -= returned_sales
        cogs_actual -= returned_actual_cost
        cogs_base -= returned_base_cost
        for row in reps.values():
            row["profit_actual"] = row["sales"] - row["cogs_actual"]
            row["profit_base"] = row["sales"] - row["cogs_base"]
        rep_rows = sorted(reps.values(), key=lambda row: -row["sales"])

        expense_categories = conn.execute(
            """
            SELECT category, COUNT(*) AS count, COALESCE(SUM(amount), 0) AS amount
            FROM operating_expenses
            WHERE spent_on BETWEEN ? AND ?
            GROUP BY category
            ORDER BY amount DESC, category COLLATE NOCASE
            """,
            (start_date, end_date),
        ).fetchall()
        expense_total = sum(float(row["amount"] or 0) for row in expense_categories)
        purchase_extras = conn.execute(
            """
            SELECT COUNT(*) AS count, COALESCE(SUM(extra_cost), 0) AS amount
            FROM purchase_orders
            WHERE status = 'received'
              AND checked_at IS NOT NULL
              AND extra_cost > 0
              AND date(COALESCE(received_at, order_date)) BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchone()
        cash_in = conn.execute(
            """
            SELECT COUNT(*) AS count, COALESCE(SUM(amount), 0) AS amount
            FROM order_payments
            WHERE paid_on BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchone()
        cash_in_methods = conn.execute(
            """
            SELECT method, COUNT(*) AS count, COALESCE(SUM(amount), 0) AS amount
            FROM order_payments
            WHERE paid_on BETWEEN ? AND ?
            GROUP BY method
            ORDER BY method
            """,
            (start_date, end_date),
        ).fetchall()
        supplier_paid = conn.execute(
            """
            SELECT COUNT(*) AS count, COALESCE(SUM(final_amount), 0) AS amount
            FROM supplier_settlements
            WHERE status = 'paid'
              AND paid_at BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchone()
        outstanding = conn.execute(
            """
            SELECT COUNT(*) AS count,
                   COALESCE(SUM(
                       o.total_due - COALESCE((
                           SELECT SUM(p.amount)
                           FROM order_payments p
                           WHERE p.order_id = o.id
                       ), 0)
                   ), 0) AS amount
            FROM orders o
            WHERE o.status = 'Fulfilled'
              AND o.total_due - COALESCE((
                  SELECT SUM(p.amount)
                  FROM order_payments p
                  WHERE p.order_id = o.id
              ), 0) > 0.5
            """
        ).fetchone()
        actual_profit = sales - cogs_actual
        base_profit = sales - cogs_base
        interest_received = float(interest_summary.get("received", 0) or 0)
        interest_paid = float(interest_summary.get("paid", 0) or 0)
        extra_total = float(purchase_extras["amount"] or 0)
        net_actual = (
            actual_profit - extra_total - expense_total
            + interest_received - interest_paid
        )
        net_base = (
            base_profit - extra_total - expense_total
            + interest_received - interest_paid
        )
        return {
            "start_date": start_date,
            "end_date": end_date,
            "sales": sales,
            "sales_count": sales_count,
            "returned_sales": returned_sales,
            "cogs_actual": cogs_actual,
            "cogs_base": cogs_base,
            "actual_profit": actual_profit,
            "base_profit": base_profit,
            "actual_margin_pct": actual_profit / sales * 100 if sales else 0,
            "base_margin_pct": base_profit / sales * 100 if sales else 0,
            "actual_fallback_lines": actual_fallback_lines,
            "base_fallback_lines": base_fallback_lines,
            "missing_actual_cost_lines": missing_actual_cost_lines,
            "expense_categories": [dict(row) for row in expense_categories],
            "expense_total": expense_total,
            "purchase_extras": dict(purchase_extras),
            "cash_in": dict(cash_in),
            "cash_in_methods": [dict(row) for row in cash_in_methods],
            "supplier_paid": dict(supplier_paid),
            "cash_movement": (
                float(cash_in["amount"] or 0)
                - float(supplier_paid["amount"] or 0)
                - expense_total
            ),
            "outstanding": dict(outstanding),
            "interest_received": interest_received,
            "interest_paid": interest_paid,
            "net_actual": net_actual,
            "net_base": net_base,
            "net_actual_margin_pct": net_actual / sales * 100 if sales else 0,
            "net_base_margin_pct": net_base / sales * 100 if sales else 0,
            "reps": rep_rows,
        }
    finally:
        conn.close()


def _sales_analysis_ranked(rows):
    ranked = sorted(rows, key=lambda row: (-row["value"], row["name"].casefold()))
    for rank, row in enumerate(ranked, start=1):
        row["rank"] = rank
    count = len(ranked)
    first_cut = max(1, count // 3) if count else 0
    second_cut = max(first_cut, (2 * count) // 3) if count else 0
    for index, row in enumerate(ranked):
        row["band"] = (
            "top" if index < first_cut
            else "middle" if index < second_cut
            else "bottom"
        )
    return ranked


def get_sales_analysis(month):
    month = str(month or "").strip()
    try:
        start = datetime.strptime(month, "%Y-%m").date().replace(day=1)
    except ValueError:
        start = date.today().replace(day=1)
        month = start.strftime("%Y-%m")
    next_month = (
        start.replace(year=start.year + 1, month=1)
        if start.month == 12
        else start.replace(month=start.month + 1)
    )
    end = next_month - timedelta(days=1)
    start_date, end_date = start.isoformat(), end.isoformat()
    conn = get_db_connection()
    try:
        visited_rows = conn.execute(
            """
            SELECT o.id, o.name, o.area, COALESCE(o.shop_type, 'Unspecified') AS shop_type,
                   COUNT(v.id) AS visits,
                   SUM(CASE WHEN v.visit_type = 'order' THEN 1 ELSE 0 END) AS order_visits
            FROM outlet_visits v
            JOIN outlets o ON o.id = v.outlet_id
            WHERE date(v.visited_at) BETWEEN ? AND ?
            GROUP BY o.id
            ORDER BY visits DESC, o.name COLLATE NOCASE
            """,
            (start_date, end_date),
        ).fetchall()
        outlet_rows = conn.execute(
            "SELECT id, name, shop_type FROM outlets"
        ).fetchall()
        outlet_ids_by_name = {}
        for outlet in outlet_rows:
            outlet_ids_by_name.setdefault(
                str(outlet["name"] or "").strip().casefold(), []
            ).append(outlet["id"])
        purchases_by_outlet = {}
        for order in conn.execute(
            """
            SELECT outlet_id, outlet_name, COUNT(*) AS count
            FROM orders
            WHERE status != 'Cancelled'
              AND date(created_at) BETWEEN ? AND ?
            GROUP BY outlet_id, outlet_name
            """,
            (start_date, end_date),
        ).fetchall():
            outlet_id = order["outlet_id"]
            if outlet_id is None:
                matching_ids = outlet_ids_by_name.get(
                    str(order["outlet_name"] or "").strip().casefold(), []
                )
                outlet_id = matching_ids[0] if len(matching_ids) == 1 else None
            if outlet_id is not None:
                purchases_by_outlet[outlet_id] = (
                    purchases_by_outlet.get(outlet_id, 0)
                    + int(order["count"] or 0)
                )

        visit_rows = [
            {
                "id": row["id"],
                "name": row["name"],
                "area": row["area"] or "",
                "shop_type": row["shop_type"] or "Unspecified",
                "visits": int(row["visits"] or 0),
                "order_visits": int(row["order_visits"] or 0),
            }
            for row in visited_rows
        ]
        ranked_visits = _sales_analysis_ranked([
            {**row, "value": row["visits"]}
            for row in visit_rows
        ])
        shops_by_type = {}
        for visited in visit_rows:
            shop_type = visited["shop_type"]
            shops_by_type.setdefault(shop_type, [])
            purchases = purchases_by_outlet.get(visited["id"], 0)
            shops_by_type[shop_type].append({
                "id": visited["id"],
                "name": visited["name"],
                "area": visited["area"],
                "purchases": purchases,
                "value": purchases,
            })
        for shop_type, shops in shops_by_type.items():
            shops_by_type[shop_type] = {
                "ranked": _sales_analysis_ranked(
                    [shop for shop in shops if shop["purchases"] > 0]
                ),
                "never": sorted(
                    [shop for shop in shops if shop["purchases"] == 0],
                    key=lambda shop: shop["name"].casefold(),
                ),
                "total_purchases": sum(shop["purchases"] for shop in shops),
            }

        current_products = conn.execute(
            """
            SELECT id, generation, product_id, product_name, unit,
                   COALESCE(sellable, 1) AS sellable, actual_base
            FROM products
            ORDER BY product_name COLLATE NOCASE
            """
        ).fetchall()

        def product_quantities(month_only):
            date_filter = (
                "AND date(o.created_at) BETWEEN ? AND ?" if month_only else ""
            )
            params = (start_date, end_date) if month_only else ()
            rows = conn.execute(
                f"""
                SELECT oi.product_pk, COALESCE(oi.product_generation, 1) AS generation,
                       oi.product_id, oi.product_name, SUM(oi.quantity) AS quantity
                FROM order_items oi
                JOIN orders o ON o.id = oi.order_id
                WHERE o.status != 'Cancelled' {date_filter}
                GROUP BY oi.product_pk, COALESCE(oi.product_generation, 1),
                         oi.product_id, oi.product_name
                """,
                params,
            ).fetchall()
            return_rows = conn.execute(
                """
                SELECT product_pk, product_generation, SUM(quantity) AS quantity
                FROM product_returns
                WHERE status = 'checked'
                  AND (? = 0 OR date(created_at) BETWEEN ? AND ?)
                GROUP BY product_pk, product_generation
                """,
                (int(month_only), start_date, end_date),
            ).fetchall()
            returned = {
                (row["product_pk"], row["product_generation"]): float(row["quantity"] or 0)
                for row in return_rows
            }
            result = {}
            for row in rows:
                key = (row["product_pk"], row["generation"])
                result[key] = {
                    "id": row["product_id"] or "",
                    "name": row["product_name"] or "",
                    "unit": "",
                    "sellable": 1,
                    "quantity": float(row["quantity"] or 0) - returned.get(key, 0),
                }
            for product in current_products:
                key = (product["id"], product["generation"])
                result.setdefault(
                    key,
                    {
                        "id": product["product_id"],
                        "name": product["product_name"],
                        "unit": product["unit"] or "",
                        "sellable": product["sellable"],
                        "quantity": 0.0,
                    },
                )
            ranked = []
            unsold = []
            for product in result.values():
                quantity = product["quantity"]
                if isinstance(quantity, float) and quantity.is_integer():
                    quantity = int(quantity)
                record = {
                    **product,
                    "quantity": quantity,
                    "value": quantity,
                }
                if quantity > 0:
                    ranked.append(record)
                elif quantity == 0 and product["sellable"]:
                    unsold.append(record)
            return {
                "ranked": _sales_analysis_ranked(ranked),
                "unsold": sorted(unsold, key=lambda item: item["name"].casefold()),
                "total_quantity": sum(item["quantity"] for item in result.values()),
            }

        products_all = product_quantities(False)
        products_month = product_quantities(True)

        profit_lines = conn.execute(
            """
            SELECT oi.id, oi.order_id, oi.product_pk,
                   COALESCE(oi.product_generation, 1) AS generation,
                   oi.product_id, oi.product_name, oi.quantity, oi.unit_price,
                   oi.line_discount, oi.actual_base_snapshot,
                   p.actual_base, o.invoice_discount
            FROM order_items oi
            JOIN orders o ON o.id = oi.order_id
            LEFT JOIN products p
              ON p.id = oi.product_pk
             AND p.generation = COALESCE(oi.product_generation, 1)
            WHERE o.status = 'Fulfilled'
              AND date(o.created_at) BETWEEN ? AND ?
            ORDER BY oi.order_id, oi.id
            """,
            (start_date, end_date),
        ).fetchall()
        gross_by_order = {}
        for line in profit_lines:
            gross_by_order[line["order_id"]] = (
                gross_by_order.get(line["order_id"], 0.0)
                + float(line["unit_price"] or 0) * float(line["quantity"] or 0)
            )
        profit_by_product = {}
        missing_cost_lines = 0
        for line in profit_lines:
            key = (line["product_pk"], line["generation"])
            product = profit_by_product.setdefault(
                key,
                {
                    "id": line["product_id"] or "",
                    "name": line["product_name"] or "",
                    "profit": 0.0,
                    "value": 0.0,
                },
            )
            line_gross = float(line["unit_price"] or 0) * float(line["quantity"] or 0)
            gross = gross_by_order.get(line["order_id"], 0)
            invoice_discount = float(line["invoice_discount"] or 0)
            allocated_discount = invoice_discount * line_gross / gross if gross else 0
            unit_cost = (
                line["actual_base_snapshot"]
                if line["actual_base_snapshot"] is not None
                else line["actual_base"]
            )
            if unit_cost is None:
                missing_cost_lines += 1
                unit_cost = 0
            profit = (
                line_gross
                - float(line["line_discount"] or 0)
                - allocated_discount
                - float(unit_cost) * float(line["quantity"] or 0)
            )
            product["profit"] += profit
            product["value"] = product["profit"]

        checked_returns = conn.execute(
            """
            SELECT order_id, product_pk, product_generation, product_id,
                   product_name, quantity, kind, amount
            FROM product_returns
            WHERE status = 'checked'
              AND date(created_at) BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchall()
        for returned in checked_returns:
            key = (returned["product_pk"], returned["product_generation"])
            product = profit_by_product.get(key)
            if product is None:
                current = conn.execute(
                    """
                    SELECT product_id, product_name, actual_base
                    FROM products
                    WHERE id = ? AND generation = ?
                    """,
                    (returned["product_pk"], returned["product_generation"]),
                ).fetchone()
                if current is None:
                    continue
                product = profit_by_product.setdefault(
                    key,
                    {
                        "id": current["product_id"],
                        "name": current["product_name"],
                        "profit": 0.0,
                        "value": 0.0,
                    },
                )
                current_cost = current["actual_base"]
            else:
                current = conn.execute(
                    """
                    SELECT actual_base FROM products
                    WHERE id = ? AND generation = ?
                    """,
                    (returned["product_pk"], returned["product_generation"]),
                ).fetchone()
                current_cost = current["actual_base"] if current else 0
            returned_cost = 0.0
            if returned["kind"] == "good":
                original_line = None
                if returned["order_id"] is not None:
                    original_line = conn.execute(
                        """
                        SELECT oi.actual_base_snapshot, p.actual_base
                        FROM order_items oi
                        LEFT JOIN products p
                          ON p.id = oi.product_pk
                         AND p.generation = COALESCE(oi.product_generation, 1)
                        WHERE oi.order_id = ? AND oi.product_pk = ?
                          AND COALESCE(oi.product_generation, 1) = ?
                        ORDER BY oi.id
                        LIMIT 1
                        """,
                        (
                            returned["order_id"],
                            returned["product_pk"],
                            returned["product_generation"],
                        ),
                    ).fetchone()
                cost = (
                    original_line["actual_base_snapshot"]
                    if original_line
                    and original_line["actual_base_snapshot"] is not None
                    else (
                        original_line["actual_base"]
                        if original_line
                        else current_cost
                    )
                )
                returned_cost = float(returned["quantity"] or 0) * float(cost or 0)
            product["profit"] += -float(returned["amount"] or 0) + returned_cost
            product["value"] = product["profit"]

        expenses = conn.execute(
            """
            SELECT category, COUNT(*) AS count, COALESCE(SUM(amount), 0) AS amount
            FROM operating_expenses
            WHERE spent_on BETWEEN ? AND ?
            GROUP BY category
            ORDER BY amount DESC, category COLLATE NOCASE
            """,
            (start_date, end_date),
        ).fetchall()
        expense_rows = _sales_analysis_ranked([
            {
                "name": row["category"],
                "count": row["count"],
                "amount": float(row["amount"] or 0),
                "value": float(row["amount"] or 0),
            }
            for row in expenses
        ])
        return {
            "month": month,
            "shops": {
                "by_type": shops_by_type,
                "total_purchases": sum(
                    shop["total_purchases"] for shop in shops_by_type.values()
                ),
            },
            "visits": {
                "ranked": ranked_visits,
                "total": sum(row["visits"] for row in visit_rows),
            },
            "products_all": products_all,
            "products_month": products_month,
            "profit": {
                "ranked": _sales_analysis_ranked(list(profit_by_product.values())),
                "total": sum(
                    product["profit"] for product in profit_by_product.values()
                ),
                "missing_cost_lines": missing_cost_lines,
            },
            "expenses": {
                "ranked": expense_rows,
                "total": sum(row["amount"] for row in expense_rows),
            },
        }
    finally:
        conn.close()


def get_pending_review_summary(limit=5):
    limit = max(1, min(int(limit), 20))
    conn = get_db_connection()
    try:
        purchases = conn.execute(
            """
            SELECT id, order_code, supplier, order_date
            FROM purchase_orders
            WHERE status = 'received' AND checked_at IS NULL
            ORDER BY received_at, id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        purchase_count = conn.execute(
            """
            SELECT COUNT(*) FROM purchase_orders
            WHERE status = 'received' AND checked_at IS NULL
            """
        ).fetchone()[0]
        returns = conn.execute(
            """
            SELECT id, product_id, product_name, quantity, created_at
            FROM product_returns
            WHERE status = 'recorded'
            ORDER BY created_at, id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return_count = conn.execute(
            "SELECT COUNT(*) FROM product_returns WHERE status = 'recorded'"
        ).fetchone()[0]
        handovers = conn.execute(
            """
            SELECT h.id, h.handover_date, h.declared_cash, r.code, r.name
            FROM delivery_handovers h
            JOIN sales_reps r ON r.id = h.rep_id
            WHERE h.status = 'pending'
            ORDER BY h.handover_date, h.id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        handover_count = conn.execute(
            "SELECT COUNT(*) FROM delivery_handovers WHERE status = 'pending'"
        ).fetchone()[0]
        return {
            "purchase_orders": {
                "count": purchase_count,
                "items": [dict(row) for row in purchases],
            },
            "returns": {
                "count": return_count,
                "items": [dict(row) for row in returns],
            },
            "handovers": {
                "count": handover_count,
                "items": [dict(row) for row in handovers],
            },
        }
    finally:
        conn.close()


def get_at_risk_report(day=None, *, show_all=False):
    conn = get_db_connection()
    try:
        sql = """
            SELECT o.id AS order_id, o.rep_name, o.outlet_name, o.status,
                   o.created_at, COALESCE(o.invoice_discount, 0) AS invoice_discount,
                   oi.id AS order_item_id, oi.product_pk, oi.product_generation,
                   oi.product_id, oi.product_name, oi.quantity, oi.unit_price,
                   oi.line_discount, oi.actual_base_snapshot,
                   p.actual_base AS current_actual_base
            FROM orders o
            JOIN order_items oi ON oi.order_id = o.id
            LEFT JOIN products p
              ON p.id = oi.product_pk
             AND p.generation = oi.product_generation
            WHERE o.status = 'New'
        """
        args = []
        if not show_all:
            sql += " AND date(o.created_at) = ?"
            args.append(day)
        sql += " ORDER BY o.created_at, o.id, oi.id"
        rows = conn.execute(sql, args).fetchall()
        marks = {
            row["order_item_id"]: dict(row)
            for row in conn.execute(
                "SELECT * FROM order_risk_marks"
            ).fetchall()
        }

        grouped = {}
        for row in rows:
            item = dict(row)
            grouped.setdefault(item["order_id"], []).append(item)

        active_orders = []
        handled_by_order = {}
        total_red = 0.0
        total_yellow = 0.0
        for order_id, items in grouped.items():
            discountable_total = sum(
                max(
                    float(item["unit_price"] or 0) * float(item["quantity"] or 0)
                    - float(item["line_discount"] or 0),
                    0.0,
                )
                for item in items
            )
            order_discount = min(
                float(items[0]["invoice_discount"] or 0),
                discountable_total,
            )
            risk_lines = []
            handled_lines = []
            for item in items:
                current = item["current_actual_base"]
                snapshot = item["actual_base_snapshot"]
                quantity = float(item["quantity"] or 0)
                if (
                    current is None
                    or snapshot is None
                    or quantity <= 0
                    or float(current) <= float(snapshot)
                ):
                    continue
                subtotal = float(item["unit_price"] or 0) * quantity
                line_discount = float(item["line_discount"] or 0)
                before_invoice_discount = max(subtotal - line_discount, 0.0)
                allocated_invoice_discount = (
                    order_discount * before_invoice_discount / discountable_total
                    if discountable_total
                    else 0.0
                )
                net_unit = (
                    before_invoice_discount - allocated_invoice_discount
                ) / quantity
                severity = "red" if net_unit < float(current) else "yellow"
                exposure = (
                    quantity * (float(current) - net_unit)
                    if severity == "red"
                    else quantity * (float(current) - float(snapshot))
                )
                line = {
                    "order_item_id": item["order_item_id"],
                    "product_id": item["product_id"],
                    "product_name": item["product_name"],
                    "quantity": quantity,
                    "net_unit": net_unit,
                    "snapshot_actual_base": float(snapshot),
                    "current_actual_base": float(current),
                    "severity": severity,
                    "exposure": round(exposure, 2),
                }
                mark = marks.get(item["order_item_id"])
                if mark and float(current) <= float(mark["actual_base"]) + 0.005:
                    line["marked_by"] = mark["marked_by"]
                    line["marked_at"] = mark["marked_at"]
                    handled_lines.append(line)
                    continue
                risk_lines.append(line)

            if risk_lines:
                red = round(sum(
                    line["exposure"]
                    for line in risk_lines
                    if line["severity"] == "red"
                ), 2)
                yellow = round(sum(
                    line["exposure"]
                    for line in risk_lines
                    if line["severity"] == "yellow"
                ), 2)
                total_red += red
                total_yellow += yellow
                first = items[0]
                active_orders.append({
                    "order_id": order_id,
                    "rep_name": first["rep_name"],
                    "outlet_name": first["outlet_name"],
                    "created_at": first["created_at"],
                    "lines": risk_lines,
                    "red": red,
                    "yellow": yellow,
                    "exposure": round(red + yellow, 2),
                })
            if handled_lines:
                first = items[0]
                handled_by_order[order_id] = {
                    "order_id": order_id,
                    "rep_name": first["rep_name"],
                    "outlet_name": first["outlet_name"],
                    "created_at": first["created_at"],
                    "lines": handled_lines,
                }

        history_by_product = {}
        for row in conn.execute(
            """
            SELECT id, product_id, generation, old_retail, new_retail,
                   old_wholesale, new_wholesale, old_actual_base, new_actual_base,
                   changed_at
            FROM price_history
            ORDER BY id
            """
        ).fetchall():
            history_by_product.setdefault(
                (row["product_id"], row["generation"]), []
            ).append(dict(row))

        review_marks = {
            (row["product_pk"], row["generation"]): dict(row)
            for row in conn.execute("SELECT * FROM price_review_marks").fetchall()
        }
        open_reviews = []
        handled_reviews = []
        products = conn.execute(
            """
            SELECT id, generation, product_id, product_name, actual_base,
                   retail, wholesale, sellable
            FROM products
            WHERE COALESCE(sellable, 1) = 1
            ORDER BY product_name COLLATE NOCASE
            """
        ).fetchall()
        for product in products:
            history = history_by_product.get(
                (product["product_id"], product["generation"]), []
            )
            actual_changes = [
                event for event in history
                if event["old_actual_base"] != event["new_actual_base"]
            ]
            if not actual_changes:
                continue
            selling_changes = [
                event for event in history
                if (
                    event["old_retail"] != event["new_retail"]
                    or event["old_wholesale"] != event["new_wholesale"]
                )
            ]
            latest_actual = actual_changes[-1]
            latest_selling_id = selling_changes[-1]["id"] if selling_changes else 0
            if latest_selling_id > latest_actual["id"]:
                continue
            previous_actual_changes = [
                event for event in actual_changes
                if event["id"] < latest_selling_id
            ]
            baseline = (
                previous_actual_changes[-1]["new_actual_base"]
                if previous_actual_changes
                else actual_changes[0]["old_actual_base"]
            )
            current = product["actual_base"]
            if baseline is None or current is None:
                continue
            change = float(current) - float(baseline)
            review = {
                "product_pk": product["id"],
                "generation": product["generation"],
                "product_id": product["product_id"],
                "product_name": product["product_name"],
                "old_actual_base": float(baseline),
                "current_actual_base": float(current),
                "change": change,
                "change_pct": (
                    change / float(baseline) * 100 if float(baseline) else None
                ),
                "change_date": (latest_actual["changed_at"] or "")[:10],
                "retail": float(product["retail"] or 0),
                "wholesale": float(product["wholesale"] or 0),
            }
            mark = review_marks.get((product["id"], product["generation"]))
            if (
                mark
                and mark["actual_base"] is not None
                and abs(float(mark["actual_base"]) - float(current)) <= 0.005
            ):
                review["marked_by"] = mark["marked_by"]
                review["marked_at"] = mark["marked_at"]
                handled_reviews.append(review)
            else:
                open_reviews.append(review)

        active_orders.sort(key=lambda order: -order["exposure"])
        handled = sorted(
            handled_by_order.values(),
            key=lambda order: order["created_at"],
            reverse=True,
        )
        open_reviews.sort(
            key=lambda item: (
                item["wholesale"] <= 0,
                item["wholesale"] - item["current_actual_base"]
                if item["wholesale"] > 0
                else 0,
            )
        )
        handled_reviews.sort(
            key=lambda item: item["marked_at"] or "",
            reverse=True,
        )
        return {
            "orders": active_orders,
            "handled": handled,
            "red_exposure": round(total_red, 2),
            "yellow_exposure": round(total_yellow, 2),
            "review": open_reviews,
            "review_handled": handled_reviews,
        }
    finally:
        conn.close()


def mark_at_risk_order(order_id, *, actor=""):
    report = get_at_risk_report(show_all=True)
    order = next(
        (item for item in report["orders"] if item["order_id"] == order_id),
        None,
    )
    if order is None:
        raise ValueError("This order has no current cost-risk lines.")
    conn = get_db_connection()
    try:
        with conn:
            for line in order["lines"]:
                conn.execute(
                    """
                    INSERT INTO order_risk_marks
                        (order_item_id, order_id, actual_base, marked_by)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(order_item_id) DO UPDATE SET
                        order_id=excluded.order_id,
                        actual_base=excluded.actual_base,
                        marked_by=excluded.marked_by,
                        marked_at=CURRENT_TIMESTAMP
                    """,
                    (
                        line["order_item_id"],
                        order_id,
                        line["current_actual_base"],
                        str(actor or "")[:120],
                    ),
                )
    finally:
        conn.close()


def unmark_at_risk_order(order_id):
    conn = get_db_connection()
    try:
        with conn:
            conn.execute(
                "DELETE FROM order_risk_marks WHERE order_id = ?", (order_id,)
            )
    finally:
        conn.close()


def mark_price_review(product_pk, generation, *, actor=""):
    conn = get_db_connection()
    try:
        product = conn.execute(
            "SELECT actual_base FROM products WHERE id=? AND generation=?",
            (product_pk, generation),
        ).fetchone()
        if product is None or product["actual_base"] is None:
            raise ValueError("Product cost is no longer available for review.")
        with conn:
            conn.execute(
                """
                INSERT INTO price_review_marks
                    (product_pk, generation, actual_base, marked_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(product_pk, generation) DO UPDATE SET
                    actual_base=excluded.actual_base,
                    marked_by=excluded.marked_by,
                    marked_at=CURRENT_TIMESTAMP
                """,
                (
                    product_pk,
                    generation,
                    product["actual_base"],
                    str(actor or "")[:120],
                ),
            )
    finally:
        conn.close()


def unmark_price_review(product_pk, generation):
    conn = get_db_connection()
    try:
        with conn:
            conn.execute(
                "DELETE FROM price_review_marks WHERE product_pk=? AND generation=?",
                (product_pk, generation),
            )
    finally:
        conn.close()


def get_order_rep_names():
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT DISTINCT rep_name FROM orders WHERE TRIM(COALESCE(rep_name, '')) != '' ORDER BY rep_name COLLATE NOCASE"
    ).fetchall()
    conn.close()
    return [row["rep_name"] for row in rows]


def get_order_dates():
    """Distinct dates that have at least one order, newest first - used
    to populate the date filter dropdown."""

    conn = get_db_connection()
    rows = conn.execute(
        "SELECT DISTINCT date(created_at) AS d FROM orders ORDER BY d DESC"
    ).fetchall()
    conn.close()
    return [r["d"] for r in rows]


def get_order(order_id, *, include_finance_details=False):
    """A single order plus its line items, or (None, None) if not found."""

    conn = get_db_connection()

    order = conn.execute(
        "SELECT * FROM orders WHERE id = ?", (order_id,)
    ).fetchone()

    if order is None:
        conn.close()
        return None, None

    items = conn.execute(
        f"""
        SELECT oi.*, p.wholesale AS current_wholesale,
               {"p.actual_base" if include_finance_details else "NULL"}
                   AS current_actual_base
        FROM order_items oi
        LEFT JOIN products p ON p.id = oi.product_pk
        WHERE oi.order_id = ?
        ORDER BY oi.id ASC
        """,
        (order_id,),
    ).fetchall()
    delivery_rep = conn.execute("""
        SELECT code, name FROM sales_reps WHERE id = ?
    """, (order["delivery_rep_id"],)).fetchone() if order["delivery_rep_id"] else None
    latest_delivery = conn.execute("""
        SELECT id, result, failure_reason, note, cash_collected, created_at,
               latitude, longitude, accuracy
        FROM delivery_attempts WHERE order_id = ? ORDER BY id DESC LIMIT 1
    """, (order_id,)).fetchone()
    delivery_items = conn.execute("""
        SELECT oi.product_name, oi.quantity AS ordered_quantity,
               COALESCE(SUM(dai.quantity), 0) AS delivered_quantity
        FROM order_items oi
        LEFT JOIN delivery_attempt_items dai ON dai.order_item_id = oi.id
        WHERE oi.order_id = ?
        GROUP BY oi.id ORDER BY oi.id
    """, (order_id,)).fetchall()
    delivery_cash = conn.execute("""
        SELECT COALESCE(SUM(cash_collected), 0) AS total
        FROM delivery_attempts WHERE order_id = ?
    """, (order_id,)).fetchone()["total"]
    payments = conn.execute("""
        SELECT id, amount, paid_on, method, reference, note, created_by, created_at
        FROM order_payments WHERE order_id = ? ORDER BY paid_on, id
    """, (order_id,)).fetchall()
    edit_history = conn.execute("""
        SELECT id, actor, before_json, after_json, created_at
        FROM order_edit_log WHERE order_id = ? ORDER BY id DESC
    """, (order_id,)).fetchall()
    latest_delivery_items = conn.execute("""
        SELECT oi.product_name, dai.quantity
        FROM delivery_attempt_items dai
        JOIN order_items oi ON oi.id = dai.order_item_id
        WHERE dai.attempt_id = ? ORDER BY dai.id
    """, (latest_delivery["id"],)).fetchall() if latest_delivery else []

    conn.close()

    order_data = dict(order)
    order_data["payments"] = [dict(row) for row in payments]
    order_data["paid_amount"] = round(
        sum(float(row["amount"] or 0) for row in payments), 2
    )
    order_total_due = (
        order_data["total_due"]
        if order_data.get("total_due") is not None
        else order_data.get("total_retail", 0)
    )
    order_data["balance_due"] = round(max(
        float(order_total_due or 0) - order_data["paid_amount"], 0
    ), 2)
    order_data["edit_history"] = [dict(row) for row in edit_history]
    order_data["delivery_rep_label"] = (
        f"{delivery_rep['code']} ({delivery_rep['name']})" if delivery_rep else ""
    )
    order_data["latest_delivery"] = dict(latest_delivery) if latest_delivery else None
    if order_data["latest_delivery"]:
        order_data["latest_delivery"]["items"] = [dict(row) for row in latest_delivery_items]
    order_data["delivery_items"] = [dict(row) for row in delivery_items]
    order_data["delivery_cash_collected"] = float(delivery_cash or 0)
    total_ordered = sum(float(item["ordered_quantity"] or 0) for item in delivery_items)
    total_delivered = sum(float(item["delivered_quantity"] or 0) for item in delivery_items)
    order_data["delivery_partial"] = (
        total_delivered > 0 and total_delivered < total_ordered - 1e-9
    )
    return order_data, [dict(i) for i in items]


def _validate_receivable_date(value, label):
    date_value = str(value or "").strip()
    try:
        parsed_date = date.fromisoformat(date_value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must use YYYY-MM-DD format.") from None
    if parsed_date.isoformat() != date_value:
        raise ValueError(f"{label} must use YYYY-MM-DD format.")
    return date_value


def _get_open_receivable_balance(conn, order_id):
    order = conn.execute(
        "SELECT status, total_due, total_retail FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if order is None:
        raise ValueError("Invoice not found.")
    if order["status"] != "Fulfilled":
        raise ValueError("Collection follow-up is only available for fulfilled invoices.")
    paid = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS total FROM order_payments WHERE order_id = ?",
        (order_id,),
    ).fetchone()["total"]
    total_due = float(
        order["total_due"]
        if order["total_due"] is not None
        else order["total_retail"] or 0
    )
    balance_due = round(max(total_due - float(paid or 0), 0), 2)
    if balance_due <= 0.005:
        raise ValueError("This invoice has no outstanding balance.")
    return balance_due


def set_receivable_due_date(order_id, due_date):
    due_date = str(due_date or "").strip()
    if due_date:
        due_date = _validate_receivable_date(due_date, "Due date")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _get_open_receivable_balance(conn, order_id)
        conn.execute(
            "UPDATE orders SET due_date = ? WHERE id = ?",
            (due_date or None, order_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_order_payment_promise(order_id, promised_on, amount, note="", *, actor=""):
    promised_on = _validate_receivable_date(promised_on, "Promise date")
    try:
        amount = round(float(amount), 2)
    except (TypeError, ValueError):
        raise ValueError("Enter a valid promised amount.") from None
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("Promised amount must be greater than zero.")
    note = str(note or "").strip()[:500]

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        balance_due = _get_open_receivable_balance(conn, order_id)
        if amount > balance_due + 0.009:
            raise ValueError("Promised amount exceeds the outstanding balance.")
        cursor = conn.execute(
            """
            INSERT INTO order_payment_promises
                (order_id, promised_on, amount, note, created_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (order_id, promised_on, amount, note, actor),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_order_collection_reminder(
    order_id, reminded_on, method="phone", note="", *, actor=""
):
    reminded_on = _validate_receivable_date(reminded_on, "Reminder date")
    allowed_methods = {"phone", "sms", "email", "in_person", "other"}
    method = str(method or "phone").strip().lower()
    if method not in allowed_methods:
        raise ValueError("Choose a valid reminder method.")
    note = str(note or "").strip()[:500]

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _get_open_receivable_balance(conn, order_id)
        cursor = conn.execute(
            """
            INSERT INTO order_collection_reminders
                (order_id, reminded_on, method, note, created_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (order_id, reminded_on, method, note, actor),
        )
        conn.commit()
        return cursor.lastrowid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_receivables_report(as_of=None):
    as_of_value = as_of.isoformat() if isinstance(as_of, date) else str(as_of or date.today())
    try:
        as_of_date = date.fromisoformat(as_of_value)
    except (TypeError, ValueError):
        raise ValueError("As-of date must use YYYY-MM-DD format.") from None
    if as_of_date.isoformat() != as_of_value:
        raise ValueError("As-of date must use YYYY-MM-DD format.")

    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT o.id, o.outlet_id, o.outlet_name, o.rep_name, o.status,
                   o.created_at, o.due_date,
                   COALESCE(o.total_due, o.total_retail, 0) AS invoice_total,
                   COALESCE(outlets.name, '') AS registered_outlet_name,
                   outlets.credit_limit,
                   COALESCE(SUM(payments.amount), 0) AS paid_amount,
                   MAX(payments.paid_on) AS last_payment_date,
                   latest_promise.promised_on AS latest_promise_on,
                   latest_promise.amount AS latest_promise_amount,
                   latest_promise.note AS latest_promise_note,
                   latest_reminder.reminded_on AS last_reminder_on,
                   latest_reminder.method AS last_reminder_method,
                   latest_reminder.note AS last_reminder_note
            FROM orders o
            LEFT JOIN outlets ON outlets.id = o.outlet_id
            LEFT JOIN order_payments payments
              ON payments.order_id = o.id AND payments.paid_on <= ?
            LEFT JOIN order_payment_promises latest_promise
              ON latest_promise.id = (
                  SELECT MAX(promise.id)
                  FROM order_payment_promises promise
                  WHERE promise.order_id = o.id
              )
            LEFT JOIN order_collection_reminders latest_reminder
              ON latest_reminder.id = (
                  SELECT MAX(reminder.id)
                  FROM order_collection_reminders reminder
                  WHERE reminder.order_id = o.id
              )
            WHERE o.status = 'Fulfilled'
              AND date(o.created_at) <= ?
            GROUP BY o.id
            HAVING MAX(
                COALESCE(o.total_due, o.total_retail, 0)
                    - COALESCE(SUM(payments.amount), 0),
                0
            ) > 0.005
            ORDER BY o.created_at ASC, o.id ASC
            """,
            (as_of_date.isoformat(), as_of_date.isoformat()),
        ).fetchall()
    finally:
        conn.close()

    aging_buckets = {
        "0-30": {"count": 0, "balance_due": 0.0},
        "31-60": {"count": 0, "balance_due": 0.0},
        "61-90": {"count": 0, "balance_due": 0.0},
        "90+": {"count": 0, "balance_due": 0.0},
    }
    outlet_balances = {}
    orders = []
    total_balance = 0.0
    total_paid = 0.0
    for row in rows:
        order = dict(row)
        total_due = float(order["invoice_total"] or 0)
        paid_amount = float(order["paid_amount"] or 0)
        balance_due = round(max(total_due - paid_amount, 0), 2)
        try:
            order_date = date.fromisoformat(str(order["created_at"])[:10])
        except (TypeError, ValueError):
            raise ValueError(
                f"Fulfilled invoice #{order['id']} has an invalid order date."
            ) from None
        days_since_order = max((as_of_date - order_date).days, 0)
        due_date_value = str(order["due_date"] or "").strip()
        due_date = None
        if due_date_value:
            try:
                due_date = date.fromisoformat(due_date_value)
            except ValueError:
                raise ValueError(
                    f"Fulfilled invoice #{order['id']} has an invalid due date."
                ) from None
            if due_date.isoformat() != due_date_value:
                raise ValueError(
                    f"Fulfilled invoice #{order['id']} has an invalid due date."
                )
        aging_start = due_date or order_date
        aging_days = max((as_of_date - aging_start).days, 0)
        days_until_due = (due_date - as_of_date).days if due_date else None
        due_status = (
            "no_due_date" if due_date is None
            else "overdue" if days_until_due < 0
            else "due_today" if days_until_due == 0
            else "due_soon" if days_until_due <= 7
            else "not_due"
        )
        aging_key = (
            "0-30" if aging_days <= 30
            else "31-60" if aging_days <= 60
            else "61-90" if aging_days <= 90
            else "90+"
        )
        order["outlet_name"] = (
            str(order["outlet_name"] or "").strip()
            or str(order["registered_outlet_name"] or "").strip()
            or "Unlinked outlet"
        )
        order["invoice_total"] = round(total_due, 2)
        order["paid_amount"] = round(paid_amount, 2)
        order["balance_due"] = balance_due
        order["days_since_order"] = days_since_order
        order["aging_days"] = aging_days
        order["due_date"] = due_date.isoformat() if due_date else ""
        order["days_until_due"] = days_until_due
        order["due_status"] = due_status
        order["last_payment_date"] = order["last_payment_date"] or ""
        order["latest_promise_on"] = order["latest_promise_on"] or ""
        order["latest_promise_amount"] = (
            round(float(order["latest_promise_amount"]), 2)
            if order["latest_promise_amount"] is not None else None
        )
        order["latest_promise_note"] = order["latest_promise_note"] or ""
        order["last_reminder_on"] = order["last_reminder_on"] or ""
        order["last_reminder_method"] = order["last_reminder_method"] or ""
        order["last_reminder_note"] = order["last_reminder_note"] or ""
        orders.append(order)

        bucket = aging_buckets[aging_key]
        bucket["count"] += 1
        bucket["balance_due"] += balance_due
        total_balance += balance_due
        total_paid += paid_amount

        outlet_key = (
            f"id:{order['outlet_id']}"
            if order["outlet_id"] is not None
            else f"name:{order['outlet_name'].casefold()}"
        )
        outlet = outlet_balances.setdefault(
            outlet_key,
            {
                "outlet_id": order["outlet_id"],
                "outlet_name": (
                    order["registered_outlet_name"] or order["outlet_name"]
                ),
                "credit_limit": order["credit_limit"],
                "invoice_count": 0,
                "balance_due": 0.0,
            },
        )
        outlet["invoice_count"] += 1
        outlet["balance_due"] += balance_due

    for bucket in aging_buckets.values():
        bucket["balance_due"] = round(bucket["balance_due"], 2)
    outlets = sorted(
        outlet_balances.values(),
        key=lambda outlet: (-outlet["balance_due"], outlet["outlet_name"].casefold()),
    )
    for outlet in outlets:
        outlet["balance_due"] = round(outlet["balance_due"], 2)

    return {
        "as_of": as_of_date.isoformat(),
        "summary": {
            "invoice_count": len(orders),
            "outstanding_total": round(total_balance, 2),
            "paid_on_open_invoices": round(total_paid, 2),
            "aging": aging_buckets,
        },
        "outlets": outlets,
        "orders": orders,
    }


def add_order_payment(
    order_id, amount, paid_on, method="cash", reference="", note="", *,
    actor="", require_fulfilled=False,
):
    allowed_methods = {"cash", "digital", "bank", "other"}
    try:
        amount = round(float(amount), 2)
        date.fromisoformat(str(paid_on))
    except (TypeError, ValueError):
        raise ValueError("Enter a valid payment date and amount.") from None
    method = str(method or "cash").strip().lower()
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("Payment amount must be greater than zero.")
    if method not in allowed_methods:
        raise ValueError("Choose a valid payment method.")
    reference = str(reference or "").strip()[:120]
    note = str(note or "").strip()[:500]

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT status, total_due, total_retail FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("Order not found.")
        if require_fulfilled and order["status"] != "Fulfilled":
            raise ValueError("Collections can only be recorded for fulfilled invoices.")
        if order["status"] == "Cancelled":
            raise ValueError("Payments cannot be added to a cancelled order.")
        paid = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM order_payments WHERE order_id = ?",
            (order_id,),
        ).fetchone()["total"]
        due = float(
            order["total_due"]
            if order["total_due"] is not None
            else order["total_retail"] or 0
        )
        if amount > max(due - float(paid or 0), 0) + 0.009:
            raise ValueError("Payment exceeds the outstanding balance.")
        conn.execute(
            """
            INSERT INTO order_payments
                (order_id, amount, paid_on, method, reference, note, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, amount, str(paid_on), method, reference, note, actor),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_order_payment(order_id, payment_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        deleted = conn.execute(
            "DELETE FROM order_payments WHERE id = ? AND order_id = ?",
            (payment_id, order_id),
        ).rowcount
        if not deleted:
            raise ValueError("Payment record not found.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_order_pricing(order_id, line_updates, invoice_discount=0, *, actor=""):
    if not isinstance(line_updates, list):
        raise ValueError("Order lines are invalid.")
    try:
        invoice_discount = float(invoice_discount or 0)
    except (TypeError, ValueError):
        raise ValueError("Invoice discount must be a valid amount.") from None
    if not math.isfinite(invoice_discount) or invoice_discount < 0:
        raise ValueError("Invoice discount must be non-negative.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT status, invoice_discount FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("Order not found.")
        if order["status"] != "New":
            raise ValueError("Only new orders can be edited.")
        if conn.execute(
            "SELECT 1 FROM delivery_attempts WHERE order_id = ? LIMIT 1",
            (order_id,),
        ).fetchone():
            raise ValueError("An order with delivery activity cannot be edited.")
        if conn.execute(
            "SELECT 1 FROM order_payments WHERE order_id = ? LIMIT 1",
            (order_id,),
        ).fetchone():
            raise ValueError("An order with recorded payments cannot be edited.")

        current = conn.execute(
            "SELECT * FROM order_items WHERE order_id = ? ORDER BY id",
            (order_id,),
        ).fetchall()
        if len(current) != len(line_updates):
            raise ValueError("Order lines cannot be added or removed during pricing edits.")
        by_id = {int(row["id"]): row for row in current}
        before = {
            "invoice_discount": float(order["invoice_discount"] or 0),
            "items": [
                {
                    "id": row["id"],
                    "quantity": row["quantity"],
                    "tier": row["selected_tier"],
                    "unit_price": row["unit_price"],
                    "discount": row["line_discount"],
                }
                for row in current
            ],
        }
        selected_subtotal = 0.0
        line_discount_total = 0.0
        total_retail = 0.0
        total_wholesale = 0.0
        updated = []
        seen_ids = set()
        for item in line_updates:
            try:
                item_id = int(item.get("id"))
                quantity = int(item.get("quantity"))
                discount = round(float(item.get("discount", 0) or 0), 2)
            except (TypeError, ValueError):
                raise ValueError("Enter valid order quantities and discounts.") from None
            if (
                item_id not in by_id or item_id in seen_ids
                or quantity < 1 or quantity > 999
            ):
                raise ValueError("Order lines or quantities are invalid.")
            if not math.isfinite(discount) or discount < 0:
                raise ValueError("Line discounts must be non-negative amounts.")
            tier = str(item.get("tier", "retail") or "retail").strip().lower()
            if tier not in {"retail", "wholesale"}:
                raise ValueError("Choose a valid price tier.")
            row = by_id[item_id]
            retail = float(row["unit_retail"] or 0)
            wholesale = float(row["unit_wholesale"] or 0)
            unit_price = retail if tier == "retail" else wholesale
            line_total = unit_price * quantity
            if discount > line_total:
                raise ValueError("A line discount cannot exceed its line total.")
            total_retail += retail * quantity
            total_wholesale += wholesale * quantity
            selected_subtotal += line_total
            line_discount_total += discount
            updated.append({
                "id": item_id,
                "quantity": quantity,
                "tier": tier,
                "unit_price": unit_price,
                "discount": discount,
                "line_retail": retail * quantity,
                "line_wholesale": wholesale * quantity,
            })
            seen_ids.add(item_id)

        if len(seen_ids) != len(current):
            raise ValueError("Order lines cannot be added or removed during pricing edits.")
        if invoice_discount > selected_subtotal - line_discount_total:
            raise ValueError("Invoice discount exceeds the remaining order total.")
        invoice_discount = round(invoice_discount, 2)
        total_due = round(
            selected_subtotal - line_discount_total - invoice_discount, 2
        )
        after = {
            "invoice_discount": invoice_discount,
            "items": [
                {
                    "id": item["id"],
                    "quantity": item["quantity"],
                    "tier": item["tier"],
                    "unit_price": item["unit_price"],
                    "discount": item["discount"],
                }
                for item in updated
            ],
        }
        if before != after:
            conn.execute(
                "DELETE FROM order_risk_marks WHERE order_id = ?", (order_id,)
            )
        for item in updated:
            conn.execute(
                """
                UPDATE order_items
                SET quantity = ?, selected_tier = ?, unit_price = ?,
                    line_discount = ?, line_retail = ?, line_wholesale = ?
                WHERE id = ? AND order_id = ?
                """,
                (
                    item["quantity"], item["tier"], item["unit_price"],
                    item["discount"], item["line_retail"],
                    item["line_wholesale"], item["id"], order_id,
                ),
            )
        conn.execute(
            """
            UPDATE orders
            SET total_retail = ?, total_wholesale = ?, invoice_discount = ?,
                total_due = ?
            WHERE id = ?
            """,
            (
                total_retail, total_wholesale, invoice_discount,
                total_due, order_id,
            ),
        )
        conn.execute(
            """
            INSERT INTO order_edit_log (order_id, actor, before_json, after_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                order_id, str(actor or ""),
                json.dumps(before, sort_keys=True),
                json.dumps(after, sort_keys=True),
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_order_status(order_id, status):
    if status not in {"New", "Fulfilled", "Cancelled"}:
        raise ValueError("Choose a valid order status.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if status == "Fulfilled" and conn.execute("""
            SELECT 1
            FROM order_items oi
            LEFT JOIN delivery_attempt_items dai ON dai.order_item_id = oi.id
            WHERE oi.order_id = ?
            GROUP BY oi.id
            HAVING COALESCE(SUM(dai.quantity), 0) < oi.quantity - 1e-9
            LIMIT 1
        """, (order_id,)).fetchone():
            if conn.execute(
                "SELECT 1 FROM delivery_attempts WHERE order_id = ? LIMIT 1",
                (order_id,),
            ).fetchone():
                raise ValueError(
                    "This order still has undelivered quantities; record or cancel the remaining delivery."
                )
        conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        if status != "New":
            conn.execute(
                "UPDATE delivery_assignments SET active = 0 WHERE order_id = ? AND active = 1",
                (order_id,),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_order(order_id):
    conn = get_db_connection()
    try:
        if conn.execute(
            "SELECT 1 FROM delivery_attempts WHERE order_id = ? LIMIT 1",
            (order_id,),
        ).fetchone():
            raise ValueError("An order with a delivery record cannot be deleted.")
        if conn.execute(
            "SELECT 1 FROM order_payments WHERE order_id = ? LIMIT 1",
            (order_id,),
        ).fetchone():
            raise ValueError("An order with payment records cannot be deleted.")
        if conn.execute(
            """
            SELECT 1 FROM order_payment_promises
            WHERE order_id = ?
            UNION ALL
            SELECT 1 FROM order_collection_reminders
            WHERE order_id = ?
            LIMIT 1
            """,
            (order_id, order_id),
        ).fetchone():
            raise ValueError("An order with collection follow-up history cannot be deleted.")
        conn.execute(
            "DELETE FROM delivery_assignments WHERE order_id = ?", (order_id,)
        )
        conn.execute("DELETE FROM order_edit_log WHERE order_id = ?", (order_id,))
        conn.execute("DELETE FROM order_risk_marks WHERE order_id = ?", (order_id,))
        conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ------------------------
# Writes: single-product CRUD (new admin features)
# ------------------------

def add_product(data):
    conn = get_db_connection()
    conn.execute(
        """
        INSERT INTO products
            (product_id, product_name, upc, unit, retail, wholesale, base_price,
             actual_base, b2c, risk_pct, category, status, description, supplier, has_image, generation)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            data.get("product_id", ""),
            data.get("product_name", ""),
            data.get("upc", 0),
            data.get("unit", "-"),
            data.get("retail", 0),
            data.get("wholesale", 0),
            data.get("base_price", 0),
            data.get("actual_base"),
            data.get("b2c", 0),
            data.get("risk_pct", 0),
            data.get("category", "General"),
            data.get("status", "In Stock"),
            data.get("description", ""),
            data.get("supplier", ""),
            1 if data.get("has_image") else 0,
            1,  # generation = 1 for new products
        ),
    )

    # Capture the new product's id RIGHT NOW, before any other INSERT on
    # this connection (like the activity_log write below) can happen -
    # last_insert_rowid() always reflects the MOST RECENT insert on the
    # connection, so if it were queried after _log_activity() runs its own
    # INSERT, it would silently return the activity_log row's id instead
    # of the product's id.
    new_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

    _log_activity(
        conn,
        event_type="product_added",
        product_id=data.get("product_id", ""),
        generation=1,
        product_name=data.get("product_name", ""),
        details="New product added",
        source="manual",
    )

    conn.commit()
    conn.close()
    return new_id


def update_product(product_pk, data):
    conn = get_db_connection()

    existing = conn.execute(
        "SELECT * FROM products WHERE id = ?", (product_pk,)
    ).fetchone()

    has_image = data.get("has_image")
    if has_image is None:
        has_image = bool(existing["has_image"]) if existing else False
    base_price = data.get("base_price", existing["base_price"] if existing else 0)
    actual_base = data.get("actual_base", existing["actual_base"] if existing else None)
    b2c = data.get("b2c", existing["b2c"] if existing else 0)
    risk_pct = data.get("risk_pct", existing["risk_pct"] if existing else 0)

    conn.execute(
        """
        UPDATE products SET
            product_id = ?,
            product_name = ?,
            upc = ?,
            unit = ?,
            base_price = ?,
            actual_base = ?,
            b2c = ?,
            risk_pct = ?,
            retail = ?,
            wholesale = ?,
            category = ?,
            status = ?,
            description = ?,
            supplier = ?,
            has_image = ?
        WHERE id = ?
        """,
        (
            data.get("product_id", ""),
            data.get("product_name", ""),
            data.get("upc", 0),
            data.get("unit", "-"),
            base_price,
            actual_base,
            b2c,
            risk_pct,
            data.get("retail", 0),
            data.get("wholesale", 0),
            data.get("category", "General"),
            data.get("status", "In Stock"),
            data.get("description", ""),
            data.get("supplier", ""),
            1 if has_image else 0,
            product_pk,
        ),
    )

    if existing is not None:
        gen = existing["generation"] if "generation" in existing.keys() else 1
        _log_price_change(
            conn,
            product_id=data.get("product_id", "") or existing["product_id"],
            product_name=data.get("product_name", "") or existing["product_name"],
            old_retail=existing["retail"],
            new_retail=data.get("retail", 0),
            old_wholesale=existing["wholesale"],
            new_wholesale=data.get("wholesale", 0),
            source="manual",
            generation=gen,
            old_base_price=existing["base_price"],
            new_base_price=base_price,
            old_actual_base=existing["actual_base"],
            new_actual_base=actual_base,
            old_b2c=existing["b2c"],
            new_b2c=b2c,
        )

        _log_status_change(
            conn,
            product_id=data.get("product_id", "") or existing["product_id"],
            product_name=data.get("product_name", "") or existing["product_name"],
            old_status=existing["status"],
            new_status=data.get("status", "In Stock"),
            generation=gen,
        )

    conn.commit()
    conn.close()


def set_product_sellable(product_pk, sellable):
    conn = get_db_connection()
    cursor = conn.execute(
        "UPDATE products SET sellable = ? WHERE id = ?",
        (1 if sellable else 0, product_pk),
    )
    conn.commit()
    updated = cursor.rowcount > 0
    conn.close()
    return updated


def delete_product(product_pk):
    conn = get_db_connection()
    try:
        if conn.execute(
            """
            SELECT 1 FROM products
            WHERE (id = ? AND pool_id IS NOT NULL AND pool_id != id)
               OR (pool_id = ? AND id != ?)
            LIMIT 1
            """,
            (product_pk, product_pk, product_pk),
        ).fetchone():
            raise ValueError(
                "This product is linked to a pack family. Unlink the family before deleting it."
            )
        if conn.execute(
            "SELECT 1 FROM stock_movements WHERE product_pk = ? LIMIT 1",
            (product_pk,),
        ).fetchone():
            raise ValueError(
                "This product has stock history and cannot be deleted. "
                "Mark it Out Of Stock instead."
            )
        if conn.execute(
            """
            SELECT 1
            FROM purchase_order_items i
            JOIN purchase_orders p ON p.id = i.purchase_order_id
            WHERE i.product_pk = ? AND p.status IN ('open', 'partial')
            LIMIT 1
            """,
            (product_pk,),
        ).fetchone():
            raise ValueError(
                "This product is on an open purchase order and cannot be deleted."
            )
        if conn.execute(
            """
            SELECT 1
            FROM purchase_request_lines l
            JOIN purchase_requests r ON r.id = l.request_id
            WHERE l.product_pk = ? AND r.status IN ('open', 'partial')
            LIMIT 1
            """,
            (product_pk,),
        ).fetchone():
            raise ValueError(
                "This product is on an open supplier request and cannot be deleted."
            )
        conn.execute("DELETE FROM stock_balances WHERE product_pk = ?", (product_pk,))
        conn.execute("DELETE FROM products WHERE id = ?", (product_pk,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ------------------------
# Bulk import (the existing "upload Excel" admin feature)
# ------------------------


def read_catalog_excel(path):
    """Read either the standard catalog workbook or the GTM Stock export."""
    with pd.ExcelFile(path) as workbook:
        if "Product Catalog" in workbook.sheet_names:
            return pd.read_excel(workbook, sheet_name="Product Catalog"), "catalog"
        if "Stock" not in workbook.sheet_names:
            raise ValueError(
                "Workbook must contain a 'Product Catalog' sheet or a supported 'Stock' sheet."
            )
        df = pd.read_excel(workbook, sheet_name="Stock")

    aliases = {
        "sku": "Product ID",
        "product id": "Product ID",
        "ပစ္စည်း": "Product Name",
        "product name": "Product Name",
        "အမျိုးအစား": "Category",
        "category": "Category",
        "ယူနစ်": "Unit",
        "unit": "Unit",
        "supplier": "Supplier",
        "stock": "Stock",
        "လက်လီ (retail)": "Retail",
        "retail": "Retail",
        "လက်ကား (wholesale)": "Wholesale",
        "wholesale": "Wholesale",
    }

    def normalized_header(value):
        return re.sub(r"\s+", " ", str(value).replace("\ufeff", "").strip()).casefold()

    rename = {}
    recognized = set()
    ignored = []
    for column in df.columns:
        key = normalized_header(column)
        if key in {"index", "unnamed: 0"}:
            ignored.append(column)
            continue
        target = aliases.get(key)
        if target is None:
            continue
        if target in recognized:
            raise ValueError(f"Stock sheet has more than one column for {target}.")
        recognized.add(target)
        rename[column] = target

    df = df.drop(columns=ignored).rename(columns=rename)
    required = (
        "Product ID",
        "Product Name",
        "Category",
        "Unit",
        "Supplier",
        "Stock",
        "Retail",
        "Wholesale",
    )
    missing = [column for column in required if column not in df.columns]
    if missing:
        raise ValueError(
            "Stock sheet is missing required columns: " + ", ".join(missing)
        )

    for column in ("Stock", "Retail", "Wholesale"):
        raw_values = df[column].map(
            lambda value: value.replace(",", "").strip()
            if isinstance(value, str)
            else value
        )
        values = pd.to_numeric(raw_values, errors="coerce")
        invalid_rows = [
            row_number
            for row_number, value in enumerate(values, start=2)
            if pd.isna(value) or not math.isfinite(float(value)) or value < 0
        ]
        if invalid_rows:
            rows = ", ".join(str(row) for row in invalid_rows[:10])
            suffix = " ..." if len(invalid_rows) > 10 else ""
            raise ValueError(
                f"{column} must contain a non-negative number on every row "
                f"(invalid rows: {rows}{suffix})."
            )
        df[column] = values

    df["Status"] = df["Stock"].gt(0).map(
        {True: "In Stock", False: "Out Of Stock"}
    )
    return df, "stock"


def validate_pricing_rows(path):
    """Row-level validation, run BEFORE any DB write.

    Confirmed with the business owner: Out Of Stock products are exempt
    from all requirements below. Only In Stock rows must have valid data.
    """

    df = pd.read_excel(path, sheet_name="Product Catalog")

    errors = []

    for _, row in df.iterrows():

        product_id = str(row.get("Product ID", "") or "").strip() or "(blank ID)"
        product_name = str(row.get("Product Name", "") or "").strip() or "unnamed"
        status = str(row.get("Status", "In Stock") or "In Stock").strip().title()
        label = f"{product_id} ({product_name})"

        if status != "In Stock":
            continue

        supplier_raw = row.get("Supplier")
        if pd.isna(supplier_raw) or str(supplier_raw).strip() == "":
            errors.append(f"{label}: Supplier is required for In Stock products.")

        base_price_raw = row.get("Base Price")

        if pd.isna(base_price_raw):
            errors.append(f"{label}: Base Price is required for In Stock products.")
            continue

        try:
            base_price = float(base_price_raw)
        except (TypeError, ValueError):
            errors.append(f"{label}: Base Price ({base_price_raw!r}) is not a valid number.")
            continue

        if base_price <= 0:
            errors.append(f"{label}: Base Price must be greater than 0 (got {base_price:,.2f}).")
            continue

        b2c_raw = row.get("B2C")
        if pd.isna(b2c_raw):
            errors.append(f"{label}: B2C price is required for In Stock products.")
        else:
            try:
                b2c = float(b2c_raw)
                if b2c < base_price:
                    errors.append(
                        f"{label}: B2C ({b2c:,.2f}) is below Base Price ({base_price:,.2f})."
                    )
            except (TypeError, ValueError):
                errors.append(f"{label}: B2C ({b2c_raw!r}) is not a valid number.")

        for field_name in ("Retail", "Wholesale"):
            raw_value = row.get(field_name)
            if pd.isna(raw_value):
                continue
            try:
                value = float(raw_value)
            except (TypeError, ValueError):
                continue
            if value < base_price:
                errors.append(
                    f"{label}: {field_name} ({value:,.2f}) is below Base Price ({base_price:,.2f})."
                )

    return errors


def backup_before_import():
    """Snapshot the live DB using SQLite's built-in .backup() API."""

    backups_dir = os.path.join(os.path.dirname(DATABASE_FILE), "backups")
    os.makedirs(backups_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(backups_dir, f"pre_import_{timestamp}.db")

    source_conn = sqlite3.connect(DATABASE_FILE)
    try:
        dest_conn = sqlite3.connect(backup_path)
        try:
            source_conn.backup(dest_conn)
        finally:
            dest_conn.close()
    finally:
        source_conn.close()

    return backup_path


def import_excel_into_db(
    path, replace=True, source="excel_upload", log_activity=True, actor="catalog upload"
):
    """Read a validated Excel file and load it into the database.

    This is an UPSERT keyed on "Product ID" (the business key, e.g.
    "GTM - 0001") rather than a wipe-and-reinsert:

    - Existing products keep their internal `id` (products.id) across
      uploads, so admin edit links and price_history stay valid.
    - Any row whose price tiers differ from what's currently in the
      database gets a price_history entry logged automatically,
      before being overwritten - this is the "diff detection" step.
    - New Product IDs are inserted as new rows.
    - replace=True (matches old behavior): any product currently in the
      DB whose Product ID is NOT present in this upload gets marked
      'Out Of Stock' rather than deleted, so it doesn't vanish from
      price history. Pass replace=False to skip this step entirely
      (pure "merge in whatever's in the file" import).
    - "Description" is an OPTIONAL column. If the uploaded sheet doesn't
      have it at all, existing descriptions are left completely untouched
      (not wiped to blank) - only a sheet that actually includes the
      column can update descriptions in bulk.
    """

    df, import_format = read_catalog_excel(path)

    df["Product ID"] = df["Product ID"].fillna("")
    df["Product Name"] = df["Product Name"].fillna("")
    has_upc_col = "UPC" in df.columns
    if has_upc_col:
        df["UPC"] = df["UPC"].fillna(0).astype(int)
    df["Unit"] = df["Unit"].fillna("-")
    df["Retail"] = df["Retail"].fillna(0)
    df["Wholesale"] = df["Wholesale"].fillna(0)
    df["Category"] = df["Category"].fillna("General")
    df["Status"] = (
        df["Status"].fillna("In Stock").astype(str).str.strip().str.title()
    )

    has_base_price_col = "Base Price" in df.columns
    has_b2c_col = "B2C" in df.columns
    if has_base_price_col:
        df["Base Price"] = df["Base Price"].fillna(0)
    if has_b2c_col:
        df["B2C"] = df["B2C"].fillna(0)

    has_description_col = "Description" in df.columns
    if has_description_col:
        df["Description"] = df["Description"].fillna("")

    # Supplier: same "optional column" treatment as Description - a sheet
    # that doesn't include this column must never wipe existing supplier
    # values in bulk, only a sheet that actually has the column updates it.
    has_supplier_col = "Supplier" in df.columns
    if has_supplier_col:
        df["Supplier"] = df["Supplier"].fillna("")

    conn = get_db_connection()

    seen_product_ids = []
    actor = str(actor or "catalog upload").strip()[:120]

    # Guard against a sheet's explicitly-typed Product ID silently
    # colliding with an ID that belonged to a NOW-DELETED product. That
    # product no longer exists in `products` (so the "existing" lookup
    # below won't find it), but its price_history/activity_log rows are
    # still keyed on that same business id - so a new, unrelated product
    # would silently inherit a stranger's history/notifications (this is
    # the exact bug already confirmed in this database for
    # GTM - 0245/0255/0256). This doesn't block the upload - it's a real
    # if rare legitimate case (re-adding a genuinely discontinued-then-
    # relisted product) - it just collects a warning so an admin can
    # verify it was intentional instead of it happening silently.
    historical_ids = set()
    for table in ("price_history", "activity_log"):
        for r in conn.execute(f"SELECT DISTINCT product_id FROM {table}").fetchall():
            pid = (r["product_id"] or "").strip()
            if pid:
                historical_ids.add(pid)
    reused_id_warnings = []

    for _, row in df.iterrows():
        product_id = str(row["Product ID"]).strip()
        product_name = str(row["Product Name"])
        unit = str(row["Unit"])
        retail = float(row["Retail"])
        wholesale = float(row["Wholesale"])
        category = str(row["Category"])
        status = str(row["Status"])

        # A blank Product ID must NEVER be looked up against the table -
        # it always means "this is a new product," never "match whatever
        # other row also happens to have a blank id." Without this guard,
        # two different blank-ID rows uploaded at different times would
        # silently collapse into the SAME database row (the second
        # "new" product would just overwrite the first's fields instead
        # of being inserted) - and since an overwrite doesn't necessarily
        # change price or status, that could mean NO activity gets logged
        # at all for what the uploader intended as a brand new product.
        existing = None
        if product_id:
            existing = conn.execute(
                "SELECT * FROM products WHERE product_id = ?", (product_id,)
            ).fetchone()

        upc = (
            int(row["UPC"])
            if has_upc_col
            else (int(existing["upc"]) if existing is not None else 0)
        )
        base_price = (
            float(row["Base Price"])
            if has_base_price_col
            else (existing["base_price"] if existing is not None else 0)
        )
        b2c = (
            float(row["B2C"])
            if has_b2c_col
            else (existing["b2c"] if existing is not None else 0)
        )

        if existing is not None:
            gen = existing["generation"] if "generation" in existing.keys() else 1
            _log_price_change(
                conn,
                product_id=product_id,
                product_name=product_name,
                old_retail=existing["retail"],
                new_retail=retail,
                old_wholesale=existing["wholesale"],
                new_wholesale=wholesale,
                source=source,
                generation=gen,
                old_base_price=existing["base_price"],
                new_base_price=base_price,
                old_actual_base=existing["actual_base"],
                new_actual_base=existing["actual_base"],
                old_b2c=existing["b2c"],
                new_b2c=b2c,
            )

            if log_activity:
                _log_status_change(
                    conn,
                    product_id=product_id,
                    product_name=product_name,
                    old_status=existing["status"],
                    new_status=status,
                    generation=gen,
                )

            # Optional columns (Description, Supplier): if this sheet
            # doesn't include the column, keep whatever's already in the
            # DB for that field rather than wiping it - only a sheet that
            # actually has the column can bulk-update it.
            description_val = str(row["Description"]) if has_description_col else existing["description"]
            supplier_val = str(row["Supplier"]) if has_supplier_col else (
                existing["supplier"] if "supplier" in existing.keys() else ""
            )

            conn.execute(
                """
                UPDATE products SET
                    product_name = ?,
                    upc = ?,
                    unit = ?,
                    retail = ?,
                    wholesale = ?,
                    base_price = ?,
                    b2c = ?,
                    category = ?,
                    status = ?,
                    description = ?,
                    supplier = ?
                WHERE product_id = ?
                """,
                (product_name, upc, unit, retail, wholesale, base_price, b2c, category, status,
                 description_val, supplier_val, product_id),
            )

            seen_product_ids.append(product_id)
        else:
            if not product_id:
                # Sheet left the Product ID blank for this row (the normal
                # way to signal "auto-assign one," same as the web Add
                # Product form) - reserve a real, never-reused id instead
                # of inserting a literal blank that could collide with a
                # future upload's blank row.
                product_id = get_next_product_id(conn)

            if product_id in historical_ids:
                reused_id_warnings.append(
                    f"{product_id} ({product_name or 'unnamed'}) was previously used by a "
                    f"different, now-deleted product - its notification/price history will "
                    f"now be shown as belonging to this new product. Double-check this ID "
                    f"was intentional."
                )

            description = str(row["Description"]) if has_description_col else ""
            supplier = str(row["Supplier"]) if has_supplier_col else ""
            conn.execute(
                """
                INSERT INTO products
                    (product_id, product_name, upc, unit, retail, wholesale,
                     base_price, b2c, category, status, description, supplier, generation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (product_id, product_name, upc, unit, retail, wholesale,
                 base_price, b2c, category, status, description, supplier, 1),
            )

            if log_activity:
                _log_activity(
                    conn,
                    event_type="product_added",
                    product_id=product_id,
                    generation=1,
                    product_name=product_name,
                    details="New product added via catalog upload",
                )

            seen_product_ids.append(product_id)

    if import_format == "stock":
        uploaded_ids = set(seen_product_ids)
        try:
            for _, row in df.iterrows():
                product_id = str(row["Product ID"]).strip()
                product = conn.execute(
                    """
                    SELECT id, product_id, product_name, unit, generation, pool_id
                    FROM products WHERE product_id = ?
                    """,
                    (product_id,),
                ).fetchone()
                if product["pool_id"] is not None and product["pool_id"] != product["id"]:
                    base_product = conn.execute(
                        "SELECT product_id FROM products WHERE id = ?",
                        (product["pool_id"],),
                    ).fetchone()
                    if base_product and base_product["product_id"] not in uploaded_ids:
                        reused_id_warnings.append(
                            f"Stock for linked pack SKU {product_id} was not reconciled; "
                            f"include its base SKU {base_product['product_id']} in the workbook."
                        )
                    continue

                target_quantity = float(row["Stock"])
                current_quantity = _stock_balance(conn, product["id"], location_id=1)
                delta = target_quantity - current_quantity
                if abs(delta) > 1e-9:
                    _record_stock_movement(
                        conn,
                        product,
                        delta,
                        "catalog_import_adjustment",
                        "Catalog Excel upload",
                        "Main warehouse quantity reconciled from the Stock worksheet.",
                        actor,
                        location_id=1,
                    )
        except Exception:
            conn.rollback()
            conn.close()
            raise

    if replace and seen_product_ids:
        placeholders = ",".join("?" for _ in seen_product_ids)

        # Fetch exactly which rows are about to flip to Out Of Stock
        # BEFORE running the bulk UPDATE below, so each one can get its
        # own activity_log entry - the UPDATE itself is a single bulk SQL
        # statement with no per-row hook to log from otherwise.
        about_to_go_oos = conn.execute(
            f"""
            SELECT product_id, product_name, status, generation FROM products
            WHERE product_id NOT IN ({placeholders})
              AND status != 'Out Of Stock'
            """,
            seen_product_ids,
        ).fetchall()

        conn.execute(
            f"""
            UPDATE products
            SET status = 'Out Of Stock'
            WHERE product_id NOT IN ({placeholders})
              AND status != 'Out Of Stock'
            """,
            seen_product_ids,
        )

        if log_activity:
            for row in about_to_go_oos:
                gen = row["generation"] if "generation" in row.keys() else 1
                _log_status_change(
                    conn,
                    product_id=row["product_id"],
                    product_name=row["product_name"],
                    old_status=row["status"],
                    new_status="Out Of Stock",
                    generation=gen,
                )

    conn.commit()
    conn.close()

    return len(df), reused_id_warnings


def _validated_stock_number(value, *, field_name, allow_zero=True):
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a valid number.")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a valid number.") from None
    if not math.isfinite(number) or (number < 0 if allow_zero else number <= 0):
        condition = "zero or greater" if allow_zero else "greater than zero"
        raise ValueError(f"{field_name} must be {condition}.")
    return number


STOCK_LOCATION_CLASSIFICATIONS = {
    "main_warehouse",
    "sub_warehouse",
    "sub_main_warehouse",
    "hq_branch",
    "main_branch",
    "sub_branch",
    "warehouse_shop",
}
STOCK_LOCATION_CLASSIFICATION_LABELS = {
    "main_warehouse": "Main warehouse",
    "sub_warehouse": "Sub-warehouse",
    "sub_main_warehouse": "Sub-main warehouse",
    "hq_branch": "Head-office branch",
    "main_branch": "Main branch",
    "sub_branch": "Sub-branch",
    "warehouse_shop": "Shop + small warehouse",
}


def get_stock_locations():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, name, is_default, parent_location_id, kind,
                   classification, city, note, land_width, land_length,
                   building_width, building_length, floors
            FROM stock_locations
            WHERE active = 1
            ORDER BY is_default DESC, name COLLATE NOCASE
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def create_stock_location(
    name,
    *,
    actor="",
    parent_location_id=None,
    kind="warehouse",
    classification=None,
    city="",
    note="",
    land_width=None,
    land_length=None,
    building_width=None,
    building_length=None,
    floors="",
) -> int:
    name = str(name or "").strip()
    actor = str(actor or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Location name is required and must be 120 characters or fewer.")
    if len(actor) > 120:
        raise ValueError("Location creator name is too long.")
    if kind not in {"warehouse", "warehouse_shop"}:
        raise ValueError("Choose a valid stock location type.")
    if classification is None:
        classification = (
            "warehouse_shop" if kind == "warehouse_shop" else "sub_warehouse"
        )
    if classification not in STOCK_LOCATION_CLASSIFICATIONS - {"main_warehouse"}:
        raise ValueError("Choose a valid location classification.")
    city = str(city or "").strip()
    note = str(note or "").strip()
    floors = str(floors or "").strip()
    if len(city) > 120 or len(note) > 1000 or len(floors) > 50:
        raise ValueError("Location details exceed the allowed length.")
    dimensions = []
    for field_name, value in (
        ("Land width", land_width),
        ("Land length", land_length),
        ("Building width", building_width),
        ("Building length", building_length),
    ):
        if value in ("", None):
            dimensions.append(None)
            continue
        try:
            dimension = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{field_name} must be a positive number.") from None
        if not math.isfinite(dimension) or not 0 < dimension <= 1_000_000:
            raise ValueError(f"{field_name} must be a positive number.")
        dimensions.append(dimension)
    if parent_location_id in ("", None):
        parent_location_id = None
    else:
        try:
            parent_location_id = int(parent_location_id)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid parent location.") from None
        if parent_location_id <= 0:
            raise ValueError("Choose a valid parent location.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM stock_locations WHERE lower(name) = lower(?)",
            (name,),
        ).fetchone():
            raise ValueError("A stock location with this name already exists.")
        if parent_location_id is not None and conn.execute(
            "SELECT 1 FROM stock_locations WHERE id = ? AND active = 1",
            (parent_location_id,),
        ).fetchone() is None:
            raise ValueError("Choose a valid parent location.")
        cursor = conn.execute(
            """
            INSERT INTO stock_locations
                (name, created_by, parent_location_id, kind, classification,
                 city, note, land_width, land_length, building_width,
                 building_length, floors)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                actor,
                parent_location_id,
                kind,
                classification,
                city,
                note,
                *dimensions,
                floors,
            ),
        )
        location_id = cursor.lastrowid
        if location_id is None:
            raise RuntimeError("The stock location was created without an identifier.")
        conn.commit()
        return location_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_stock_location(
    location_id,
    name,
    *,
    parent_location_id=None,
    kind="warehouse",
    classification="sub_warehouse",
    city="",
    note="",
    land_width=None,
    land_length=None,
    building_width=None,
    building_length=None,
    floors="",
):
    try:
        location_id = int(location_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid stock location.") from None
    name = str(name or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Location name is required and must be 120 characters or fewer.")
    if kind not in {"warehouse", "warehouse_shop"}:
        raise ValueError("Choose a valid stock location type.")
    if classification not in STOCK_LOCATION_CLASSIFICATIONS:
        raise ValueError("Choose a valid location classification.")
    city = str(city or "").strip()
    note = str(note or "").strip()
    floors = str(floors or "").strip()
    if len(city) > 120 or len(note) > 1000 or len(floors) > 50:
        raise ValueError("Location details exceed the allowed length.")
    dimensions = []
    for field_name, value in (
        ("Land width", land_width),
        ("Land length", land_length),
        ("Building width", building_width),
        ("Building length", building_length),
    ):
        if value in ("", None):
            dimensions.append(None)
            continue
        try:
            dimension = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{field_name} must be a positive number.") from None
        if not math.isfinite(dimension) or not 0 < dimension <= 1_000_000:
            raise ValueError(f"{field_name} must be a positive number.")
        dimensions.append(dimension)
    if parent_location_id in ("", None):
        parent_location_id = None
    else:
        try:
            parent_location_id = int(parent_location_id)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid parent location.") from None
        if parent_location_id <= 0 or parent_location_id == location_id:
            raise ValueError("Choose a valid parent location.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT * FROM stock_locations WHERE id = ? AND active = 1",
            (location_id,),
        ).fetchone()
        if current is None:
            raise ValueError("Choose a valid stock location.")
        if current["is_default"] and (
            name != current["name"]
            or parent_location_id is not None
            or classification != "main_warehouse"
            or kind != current["kind"]
        ):
            raise ValueError("The default stock location cannot be reclassified.")
        if conn.execute(
            """
            SELECT 1 FROM stock_locations
            WHERE lower(name) = lower(?) AND id != ?
            """,
            (name, location_id),
        ).fetchone():
            raise ValueError("A stock location with this name already exists.")
        if parent_location_id is not None:
            parent = conn.execute(
                "SELECT 1 FROM stock_locations WHERE id = ? AND active = 1",
                (parent_location_id,),
            ).fetchone()
            if parent is None:
                raise ValueError("Choose a valid parent location.")
            descendants = conn.execute(
                """
                WITH RECURSIVE descendants(id) AS (
                    SELECT id FROM stock_locations WHERE parent_location_id = ?
                    UNION ALL
                    SELECT child.id FROM stock_locations child
                    JOIN descendants ON child.parent_location_id = descendants.id
                )
                SELECT 1 FROM descendants WHERE id = ?
                """,
                (location_id, parent_location_id),
            ).fetchone()
            if descendants:
                raise ValueError("A location cannot be moved beneath its own child.")
        if kind != current["kind"] and conn.execute(
            """
            SELECT 1 FROM stock_display_balances
            WHERE location_id = ? AND quantity != 0
            """,
            (location_id,),
        ).fetchone():
            raise ValueError("Move display stock before changing this location type.")
        conn.execute(
            """
            UPDATE stock_locations
            SET name = ?, parent_location_id = ?, kind = ?, classification = ?,
                city = ?, note = ?, land_width = ?, land_length = ?,
                building_width = ?, building_length = ?, floors = ?
            WHERE id = ?
            """,
            (
                name,
                parent_location_id,
                kind,
                classification,
                city,
                note,
                *dimensions,
                floors,
                location_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_stock_location(location_id):
    try:
        location_id = int(location_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid stock location.") from None
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location = conn.execute(
            "SELECT id, is_default FROM stock_locations WHERE id = ? AND active = 1",
            (location_id,),
        ).fetchone()
        if location is None:
            raise ValueError("Choose a valid stock location.")
        if location["is_default"]:
            raise ValueError("The default stock location cannot be deleted.")
        blockers = (
            (
                "child locations",
                "SELECT 1 FROM stock_locations WHERE parent_location_id = ? AND active = 1",
            ),
            (
                "assigned staff",
                "SELECT 1 FROM staff_user_stock_locations WHERE location_id = ?",
            ),
            (
                "stock on hand",
                "SELECT 1 FROM stock_balances WHERE location_id = ? AND quantity != 0",
            ),
            (
                "display stock",
                "SELECT 1 FROM stock_display_balances WHERE location_id = ? AND quantity != 0",
            ),
            (
                "stock assigned to storage places",
                """
                SELECT 1
                FROM stock_storage_places places
                JOIN stock_place_balances balances ON balances.place_id = places.id
                WHERE places.location_id = ?
                  AND places.active = 1
                  AND balances.quantity != 0
                """,
            ),
            (
                "open transfers",
                """
                SELECT 1 FROM stock_transfers
                WHERE (from_location_id = ? OR to_location_id = ?)
                  AND status IN ('pending', 'loading', 'transit', 'partial')
                """,
            ),
        )
        for label, query in blockers:
            params = (
                (location_id, location_id)
                if "OR to_location_id" in query
                else (location_id,)
            )
            if conn.execute(query, params).fetchone():
                raise ValueError(f"Resolve {label} before deleting this location.")
        conn.execute(
            "UPDATE stock_storage_places SET active = 0 WHERE location_id = ?",
            (location_id,),
        )
        conn.execute(
            "UPDATE stock_locations SET active = 0 WHERE id = ?", (location_id,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _validated_stock_location_id(conn, location_id):
    try:
        location_id = int(location_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid stock location.") from None
    if location_id < 1 or conn.execute(
        "SELECT 1 FROM stock_locations WHERE id = ? AND active = 1",
        (location_id,),
    ).fetchone() is None:
        raise ValueError("Choose a valid stock location.")
    return location_id


def _stock_unit_factor(conn, product_pk):
    row = conn.execute(
        "SELECT id, pool_id, pack_factor FROM products WHERE id = ?",
        (product_pk,),
    ).fetchone()
    if row is None:
        raise ValueError("Product not found.")
    if row["pool_id"] and row["pool_id"] != row["id"]:
        return float(row["pack_factor"] or 1)
    return 1.0


def _expiry_batch_allocations(
    conn, base_product_pk, location_id, base_quantity, *, purchase_order_id=None
):
    if base_quantity <= 0:
        return []
    query = """
        SELECT b.id AS batch_id, balances.remaining_base_quantity
        FROM stock_batch_balances balances
        JOIN purchase_receipt_batches b ON b.id = balances.batch_id
        JOIN products p ON p.id = b.product_pk
        WHERE balances.location_id = ?
          AND balances.remaining_base_quantity > 0
          AND b.expiry_date IS NOT NULL
          AND CASE WHEN p.pool_id IS NULL OR p.pool_id = p.id
                   THEN p.id ELSE p.pool_id END = ?
    """
    params = [location_id, base_product_pk]
    if purchase_order_id is not None:
        query += " AND b.purchase_order_id = ?"
        params.append(purchase_order_id)
    query += " ORDER BY b.expiry_date, b.received_at, b.id"
    rows = conn.execute(query, params).fetchall()
    remaining = base_quantity
    allocations = []
    for row in rows:
        allocated = min(float(row["remaining_base_quantity"]), remaining)
        if allocated > 0:
            allocations.append((row["batch_id"], allocated))
            remaining -= allocated
        if remaining <= 1e-9:
            break
    return allocations


def _consume_expiry_batches(
    conn, base_product_pk, location_id, base_quantity, *, purchase_order_id=None
):
    allocations = _expiry_batch_allocations(
        conn,
        base_product_pk,
        location_id,
        base_quantity,
        purchase_order_id=purchase_order_id,
    )
    for batch_id, quantity in allocations:
        conn.execute(
            """
            UPDATE stock_batch_balances
            SET remaining_base_quantity = MAX(0, remaining_base_quantity - ?)
            WHERE batch_id = ? AND location_id = ?
            """,
            (quantity, batch_id, location_id),
        )
    return allocations


def _display_expiry_batch_allocations(conn, base_product_pk, location_id, base_quantity):
    if base_quantity <= 0:
        return []
    rows = conn.execute(
        """
        SELECT b.id AS batch_id, balances.remaining_base_quantity
        FROM stock_display_batch_balances balances
        JOIN purchase_receipt_batches b ON b.id = balances.batch_id
        JOIN products p ON p.id = b.product_pk
        WHERE balances.location_id = ?
          AND balances.remaining_base_quantity > 0
          AND b.expiry_date IS NOT NULL
          AND CASE WHEN p.pool_id IS NULL OR p.pool_id = p.id
                   THEN p.id ELSE p.pool_id END = ?
        ORDER BY b.expiry_date, b.received_at, b.id
        """,
        (location_id, base_product_pk),
    ).fetchall()
    remaining = base_quantity
    allocations = []
    for row in rows:
        allocated = min(float(row["remaining_base_quantity"]), remaining)
        if allocated > 0:
            allocations.append((row["batch_id"], allocated))
            remaining -= allocated
        if remaining <= 1e-9:
            break
    return allocations


def _consume_display_expiry_batches(conn, base_product_pk, location_id, base_quantity):
    allocations = _display_expiry_batch_allocations(
        conn, base_product_pk, location_id, base_quantity
    )
    for batch_id, quantity in allocations:
        conn.execute(
            """
            UPDATE stock_display_batch_balances
            SET remaining_base_quantity = MAX(0, remaining_base_quantity - ?)
            WHERE batch_id = ? AND location_id = ?
            """,
            (quantity, batch_id, location_id),
        )
    return allocations


def _add_display_batches(conn, allocations, location_id):
    for batch_id, quantity in allocations:
        if conn.execute(
            "SELECT 1 FROM purchase_receipt_batches WHERE id = ?", (batch_id,)
        ).fetchone() is None:
            raise ValueError("An expiry batch for this display transfer no longer exists.")
        conn.execute(
            """
            INSERT INTO stock_display_batch_balances
                (batch_id, location_id, remaining_base_quantity)
            VALUES (?, ?, ?)
            ON CONFLICT(batch_id, location_id) DO UPDATE SET
                remaining_base_quantity =
                    stock_display_batch_balances.remaining_base_quantity + excluded.remaining_base_quantity
            """,
            (batch_id, location_id, quantity),
        )


def _restore_expiry_batches(conn, allocations_json, location_id):
    try:
        allocations = json.loads(allocations_json or "[]")
    except (TypeError, json.JSONDecodeError):
        raise ValueError("Expiry batch allocation history is invalid.") from None
    if not isinstance(allocations, list):
        raise ValueError("Expiry batch allocation history is invalid.")
    for allocation in allocations:
        if not isinstance(allocation, list) or len(allocation) != 2:
            raise ValueError("Expiry batch allocation history is invalid.")
        try:
            batch_id = int(allocation[0])
            quantity = float(allocation[1])
        except (TypeError, ValueError):
            raise ValueError("Expiry batch allocation history is invalid.") from None
        if batch_id < 1 or not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("Expiry batch allocation history is invalid.")
        if conn.execute(
            "SELECT 1 FROM purchase_receipt_batches WHERE id = ?", (batch_id,)
        ).fetchone() is None:
            raise ValueError("An expiry batch for this supplier return no longer exists.")
        conn.execute(
            """
            INSERT INTO stock_batch_balances
                (batch_id, location_id, remaining_base_quantity)
            VALUES (?, ?, ?)
            ON CONFLICT(batch_id, location_id) DO UPDATE SET
                remaining_base_quantity =
                    stock_batch_balances.remaining_base_quantity + excluded.remaining_base_quantity
            """,
            (batch_id, location_id, quantity),
        )


def _stock_balance(conn, product_pk, location_id=1):
    row = conn.execute(
        "SELECT quantity FROM stock_balances WHERE product_pk = ? AND location_id = ?",
        (product_pk, location_id),
    ).fetchone()
    return float(row["quantity"]) if row else 0.0


def _display_stock_balance(conn, product_pk, location_id):
    row = conn.execute(
        """
        SELECT quantity FROM stock_display_balances
        WHERE product_pk = ? AND location_id = ?
        """,
        (product_pk, location_id),
    ).fetchone()
    return float(row["quantity"]) if row else 0.0


def _stock_location_kind(conn, location_id):
    row = conn.execute(
        "SELECT kind FROM stock_locations WHERE id = ?", (location_id,)
    ).fetchone()
    return row["kind"] if row else None


def _validated_stock_place_id(conn, place_id, location_id, *, allow_none=True):
    if place_id in ("", None):
        if allow_none:
            return None
        raise ValueError("Choose a storage place.")
    try:
        place_id = int(place_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid storage place.") from None
    if conn.execute(
        """
        SELECT 1 FROM stock_storage_places
        WHERE id = ? AND location_id = ? AND active = 1
        """,
        (place_id, location_id),
    ).fetchone() is None:
        raise ValueError("Choose a valid storage place.")
    return place_id


def _stock_place_quantity(conn, place_id, base_product_pk):
    row = conn.execute(
        """
        SELECT quantity FROM stock_place_balances
        WHERE place_id = ? AND product_pk = ?
        """,
        (place_id, base_product_pk),
    ).fetchone()
    return float(row["quantity"]) if row else 0.0


def _change_stock_place_quantity(conn, place_id, base_product_pk, delta):
    current = _stock_place_quantity(conn, place_id, base_product_pk)
    new_quantity = current + delta
    if new_quantity < -1e-9:
        raise ValueError("Insufficient stock in the selected storage place.")
    conn.execute(
        """
        INSERT INTO stock_place_balances
            (place_id, product_pk, quantity, updated_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(place_id, product_pk) DO UPDATE SET
            quantity = excluded.quantity,
            updated_at = CURRENT_TIMESTAMP
        """,
        (place_id, base_product_pk, max(0.0, new_quantity)),
    )


def _ensure_stock_is_unplaced_for_pack_change(conn, product_pks):
    product_pks = sorted(set(product_pks))
    placeholders = ", ".join("?" for _ in product_pks)
    if conn.execute(
        f"""
        SELECT 1 FROM stock_place_balances
        WHERE product_pk IN ({placeholders}) AND quantity > 1e-9
        LIMIT 1
        """,
        product_pks,
    ).fetchone():
        raise ValueError(
            "Move stock out of storage places before changing linked pack products."
        )


def _deduct_stock_from_places(
    conn, base_product_pk, location_id, base_quantity, explicit_place_id=None
):
    if explicit_place_id is not None:
        place_id = _validated_stock_place_id(
            conn, explicit_place_id, location_id, allow_none=False
        )
        _change_stock_place_quantity(
            conn, place_id, base_product_pk, -base_quantity
        )
        return

    balances = conn.execute(
        """
        SELECT b.place_id, b.quantity
        FROM stock_place_balances b
        JOIN stock_storage_places p ON p.id = b.place_id
        WHERE p.location_id = ? AND b.product_pk = ? AND b.quantity > 0
        ORDER BY b.place_id
        """,
        (location_id, base_product_pk),
    ).fetchall()
    allocated = sum(float(row["quantity"]) for row in balances)
    unplaced = _stock_balance(conn, base_product_pk, location_id) - allocated
    remaining = max(0.0, base_quantity - max(0.0, unplaced))
    for row in balances:
        if remaining <= 1e-9:
            break
        taken = min(float(row["quantity"]), remaining)
        _change_stock_place_quantity(
            conn, row["place_id"], base_product_pk, -taken
        )
        remaining -= taken
    if remaining > 1e-9:
        raise ValueError("Storage-place balances exceed the location stock balance.")


def _offline_order_overstock(conn, items, location_id=1):
    requested_by_pool = {}
    for item in items:
        product_pk = int(item["product_pk"])
        quantity = float(item["quantity"])
        product = conn.execute(
            "SELECT id, pool_id, pack_factor FROM products WHERE id = ?",
            (product_pk,),
        ).fetchone()
        if product is None:
            return True
        factor = float(product["pack_factor"] or 1)
        if not math.isfinite(factor) or factor <= 0:
            return True
        pool_id = int(product["pool_id"] or product["id"])
        requested_by_pool[pool_id] = (
            requested_by_pool.get(pool_id, 0.0) + quantity * factor
        )
    return any(
        _stock_balance(conn, pool_id, location_id) + 1e-9 < requested
        for pool_id, requested in requested_by_pool.items()
    )


def _record_stock_movement(
    conn,
    product,
    delta,
    movement_type,
    reference,
    note,
    actor,
    location_id=1,
    batch_purchase_order_id=None,
    place_id=None,
    zone=None,
):
    location_id = _validated_stock_location_id(conn, location_id)
    if zone is None:
        zone = (
            "display"
            if movement_type == "sale_delivery"
            and _stock_location_kind(conn, location_id) == "warehouse_shop"
            else "warehouse"
        )
    if zone not in {"warehouse", "display"}:
        raise ValueError("Choose a valid stock zone.")
    if zone == "display" and _stock_location_kind(conn, location_id) != "warehouse_shop":
        raise ValueError("Display stock is only available at warehouse-shop locations.")
    if zone == "display" and place_id is not None:
        raise ValueError("Display stock cannot be assigned to a warehouse storage place.")
    relation = conn.execute(
        "SELECT pool_id, pack_factor FROM products WHERE id = ?",
        (product["id"],),
    ).fetchone()
    pool_id = relation["pool_id"] if relation else None
    base_product_pk = pool_id or product["id"]
    factor = _stock_unit_factor(conn, product["id"])
    if factor > 1 and abs(abs(delta) - round(abs(delta))) > 1e-9:
        raise ValueError("Pack stock movements must use whole-pack quantities.")
    current_quantity = (
        _display_stock_balance(conn, base_product_pk, location_id)
        if zone == "display"
        else _stock_balance(conn, base_product_pk, location_id)
    )
    new_quantity = current_quantity + delta * factor
    if not math.isfinite(new_quantity):
        raise ValueError("Stock movement produces an invalid balance.")
    if new_quantity < -1e-9:
        available = current_quantity / factor
        raise ValueError(
            f"Insufficient stock for {product['product_name']}: "
            f"{available:g} {product['unit'] or ''} available."
        )
    if abs(new_quantity) < 1e-9:
        new_quantity = 0.0
    displayed_quantity = new_quantity / factor
    if delta < 0 and zone == "warehouse":
        _deduct_stock_from_places(
            conn,
            base_product_pk,
            location_id,
            abs(delta) * factor,
            explicit_place_id=place_id,
        )
    elif delta >= 0 and place_id is not None:
        raise ValueError("Receipts cannot be assigned directly to a storage place.")

    conn.execute(
        """
        INSERT INTO stock_movements
            (product_pk, product_id, product_name, unit, generation, location_id, delta,
             balance_after, zone, movement_type, reference, note, created_by, place_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            product["id"],
            product["product_id"],
            product["product_name"],
            product["unit"] or "",
            product["generation"] or 1,
            location_id,
            delta,
            displayed_quantity,
            zone,
            movement_type,
            reference,
            note,
            actor,
            place_id,
        ),
    )
    movement_id = conn.execute(
        "SELECT last_insert_rowid() AS id"
    ).fetchone()["id"]
    balance_table = (
        "stock_display_balances" if zone == "display" else "stock_balances"
    )
    conn.execute(
        f"""
        INSERT INTO {balance_table} (product_pk, location_id, quantity, updated_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(product_pk, location_id) DO UPDATE SET
            quantity = excluded.quantity,
            updated_at = CURRENT_TIMESTAMP
        """,
        (base_product_pk, location_id, new_quantity),
    )
    if delta < 0:
        if zone == "display":
            _consume_display_expiry_batches(
                conn, base_product_pk, location_id, abs(delta) * factor
            )
        else:
            _consume_expiry_batches(
                conn,
                base_product_pk,
                location_id,
                abs(delta) * factor,
                purchase_order_id=batch_purchase_order_id,
            )
    return movement_id, displayed_quantity


def record_stock_movement(
    product_pk,
    quantity,
    movement_type,
    *,
    reference="",
    note="",
    actor="",
    location_id=1,
):
    quantity = _validated_stock_number(
        quantity, field_name="Quantity", allow_zero=False
    )
    if movement_type not in {"receipt", "issue"}:
        raise ValueError("Choose a valid stock movement type.")
    delta = quantity if movement_type == "receipt" else -quantity
    reference = str(reference or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    if len(reference) > 120 or len(note) > 500 or len(actor) > 120:
        raise ValueError("Stock movement details are too long.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        product = conn.execute(
            "SELECT id, product_id, product_name, unit, generation FROM products WHERE id = ?",
            (product_pk,),
        ).fetchone()
        if product is None:
            raise ValueError("Product not found.")
        movement_id, _new_quantity = _record_stock_movement(
            conn, product, delta, movement_type, reference, note, actor,
            location_id=location_id,
        )
        conn.commit()
        return movement_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _transfer_stock_display(
    conn, product, quantity, location_id, direction, actor, reference, note
):
    location_id = _validated_stock_location_id(conn, location_id)
    if _stock_location_kind(conn, location_id) != "warehouse_shop":
        raise ValueError("Display stock requires a warehouse-shop location.")
    if direction not in {"to_display", "to_warehouse"}:
        raise ValueError("Choose a valid display-stock transfer direction.")

    factor = _stock_unit_factor(conn, product["id"])
    base_product_pk = (
        conn.execute(
            "SELECT pool_id FROM products WHERE id = ?", (product["id"],)
        ).fetchone()["pool_id"]
        or product["id"]
    )
    base_quantity = quantity * factor
    if direction == "to_display":
        batches = _expiry_batch_allocations(
            conn, base_product_pk, location_id, base_quantity
        )
        _record_stock_movement(
            conn, product, -quantity, "display_transfer_out", reference, note,
            actor, location_id=location_id, zone="warehouse",
        )
        _record_stock_movement(
            conn, product, quantity, "display_transfer_in", reference, note,
            actor, location_id=location_id, zone="display",
        )
        _add_display_batches(conn, batches, location_id)
    else:
        batches = _display_expiry_batch_allocations(
            conn, base_product_pk, location_id, base_quantity
        )
        _record_stock_movement(
            conn, product, -quantity, "display_transfer_out", reference, note,
            actor, location_id=location_id, zone="display",
        )
        _record_stock_movement(
            conn, product, quantity, "display_transfer_in", reference, note,
            actor, location_id=location_id, zone="warehouse",
        )
        _add_transfer_batches(conn, batches, location_id)


def transfer_stock_display(
    product_pk,
    quantity,
    location_id,
    direction,
    *,
    actor="",
    reference="",
    note="",
):
    quantity = _validated_stock_number(
        quantity, field_name="Quantity", allow_zero=False
    )
    reference = str(reference or "").strip() or "DISPLAY-TRANSFER"
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    if len(reference) > 120 or len(note) > 500 or len(actor) > 120:
        raise ValueError("Display transfer details are too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        product = conn.execute(
            """
            SELECT id, product_id, product_name, unit, generation
            FROM products WHERE id = ?
            """,
            (product_pk,),
        ).fetchone()
        if product is None:
            raise ValueError("Product not found.")
        _transfer_stock_display(
            conn, product, quantity, location_id, direction, actor, reference, note
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def transfer_all_stock_to_display(location_id, *, actor=""):
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Display transfer actor name is too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        if _stock_location_kind(conn, location_id) != "warehouse_shop":
            raise ValueError("Display stock requires a warehouse-shop location.")
        products = conn.execute(
            """
            SELECT p.id, p.product_id, p.product_name, p.unit, p.generation,
                   balances.quantity
            FROM stock_balances balances
            JOIN products p ON p.id = balances.product_pk
            WHERE balances.location_id = ? AND balances.quantity > 1e-9
              AND (p.pool_id IS NULL OR p.pool_id = p.id)
            ORDER BY p.id
            """,
            (location_id,),
        ).fetchall()
        for product in products:
            _transfer_stock_display(
                conn, product, float(product["quantity"]), location_id,
                "to_display", actor, "DISPLAY-TRANSFER-ALL",
                "Bulk issue from warehouse to display.",
            )
        conn.commit()
        return len(products)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_stock_loss(
    product_pk,
    quantity,
    location_id,
    kind,
    reason,
    *,
    note="",
    actor="",
    place_id=None,
    zone="warehouse",
):
    quantity = _validated_stock_number(
        quantity, field_name="Loss quantity", allow_zero=False
    )
    if kind not in {"damage", "loss", "expiry"}:
        raise ValueError("Choose a valid stock loss classification.")
    reason = str(reason or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    if not reason:
        raise ValueError("A reason is required for a stock loss.")
    if len(reason) > 500 or len(note) > 500 or len(actor) > 120:
        raise ValueError("Stock loss details are too long.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        if zone not in {"warehouse", "display"}:
            raise ValueError("Choose a valid stock zone.")
        if zone == "display" and place_id not in ("", None):
            raise ValueError("Display stock cannot be assigned to a warehouse storage place.")
        place_id = _validated_stock_place_id(
            conn, place_id, location_id, allow_none=True
        )
        product = conn.execute(
            """
            SELECT id, product_id, product_name, unit, generation
            FROM products WHERE id = ?
            """,
            (product_pk,),
        ).fetchone()
        if product is None:
            raise ValueError("Product not found.")
        movement_id, _balance = _record_stock_movement(
            conn,
            product,
            -quantity,
            kind,
            "LOSS",
            reason,
            actor,
            location_id=location_id,
            place_id=place_id,
            zone=zone,
        )
        reference = f"LOSS-{movement_id}"
        conn.execute(
            "UPDATE stock_movements SET reference = ? WHERE id = ?",
            (reference, movement_id),
        )
        cursor = conn.execute(
            """
            INSERT INTO stock_loss_records
                (stock_movement_id, location_id, place_id, quantity, kind, reason,
                 note, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                movement_id,
                location_id,
                place_id,
                quantity,
                kind,
                reason,
                note,
                actor,
            ),
        )
        loss_id = cursor.lastrowid
        if loss_id is None:
            raise RuntimeError("The stock loss was recorded without an identifier.")
        conn.commit()
        return loss_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_stock_losses(location_id, limit=200):
    conn = get_db_connection()
    try:
        location_id = _validated_stock_location_id(conn, location_id)
        rows = conn.execute(
            """
            SELECT losses.*, movements.product_pk, movements.product_id,
                   movements.product_name, movements.unit,
                   movements.zone,
                   locations.name AS location_name,
                   places.name AS place_name
            FROM stock_loss_records losses
            JOIN stock_movements movements
              ON movements.id = losses.stock_movement_id
            JOIN stock_locations locations ON locations.id = losses.location_id
            LEFT JOIN stock_storage_places places ON places.id = losses.place_id
            WHERE losses.location_id = ?
            ORDER BY losses.id DESC
            LIMIT ?
            """,
            (location_id, max(1, min(int(limit), 500))),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def create_stock_place(
    location_id,
    name,
    *,
    kind="zone",
    parent_id=None,
    note="",
    actor="",
):
    allowed_kinds = {
        "inside", "outside", "floor", "zone", "block",
        "section", "row", "line", "shelf",
    }
    name = str(name or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    if not name or len(name) > 120:
        raise ValueError("Storage-place name is required and limited to 120 characters.")
    if kind not in allowed_kinds:
        raise ValueError("Choose a valid storage-place type.")
    if len(note) > 500 or len(actor) > 120:
        raise ValueError("Storage-place details are too long.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        parent_id = _validated_stock_place_id(
            conn, parent_id, location_id, allow_none=True
        )
        duplicate = conn.execute(
            """
            SELECT 1 FROM stock_storage_places
            WHERE location_id = ? AND active = 1
              AND lower(name) = lower(?)
              AND COALESCE(parent_id, 0) = COALESCE(?, 0)
            """,
            (location_id, name, parent_id),
        ).fetchone()
        if duplicate:
            raise ValueError(
                "A storage place with that name already exists under this parent."
            )
        cursor = conn.execute(
            """
            INSERT INTO stock_storage_places
                (location_id, parent_id, name, kind, note, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (location_id, parent_id, name, kind, note, actor),
        )
        place_id = cursor.lastrowid
        if place_id is None:
            raise RuntimeError("The storage place was created without an identifier.")
        conn.commit()
        return place_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_stock_places(location_id):
    conn = get_db_connection()
    try:
        location_id = _validated_stock_location_id(conn, location_id)
        rows = conn.execute(
            """
            SELECT p.*, COALESCE(SUM(b.quantity), 0) AS stock_quantity
            FROM stock_storage_places p
            LEFT JOIN stock_place_balances b ON b.place_id = p.id
            WHERE p.location_id = ? AND p.active = 1
            GROUP BY p.id
            ORDER BY p.parent_id IS NOT NULL, p.parent_id, p.name COLLATE NOCASE
            """,
            (location_id,),
        ).fetchall()
        places = [dict(row) for row in rows]
        by_id = {place["id"]: place for place in places}

        def place_path(place):
            parts = []
            seen = set()
            current = place
            while current and current["id"] not in seen:
                seen.add(current["id"])
                parts.append(current["name"])
                current = by_id.get(current["parent_id"])
            return " / ".join(reversed(parts))

        for place in places:
            place["path"] = place_path(place)
        return places
    finally:
        conn.close()


def delete_stock_place(location_id, place_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        place_id = _validated_stock_place_id(
            conn, place_id, location_id, allow_none=False
        )
        if conn.execute(
            """
            SELECT 1 FROM stock_storage_places
            WHERE parent_id = ? AND active = 1
            """,
            (place_id,),
        ).fetchone():
            raise ValueError("Move or remove the child places before deleting this place.")
        if conn.execute(
            """
            SELECT 1 FROM stock_place_balances
            WHERE place_id = ? AND quantity > 1e-9
            """,
            (place_id,),
        ).fetchone():
            raise ValueError("Move the stock out of this place before deleting it.")
        conn.execute(
            "UPDATE stock_storage_places SET active = 0 WHERE id = ?",
            (place_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def move_stock_between_places(
    product_pk,
    quantity,
    location_id,
    from_place_id,
    to_place_id,
    *,
    actor="",
):
    quantity = _validated_stock_number(
        quantity, field_name="Storage-place quantity", allow_zero=False
    )
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Storage-place actor name is too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        from_place_id = _validated_stock_place_id(
            conn, from_place_id, location_id, allow_none=True
        )
        to_place_id = _validated_stock_place_id(
            conn, to_place_id, location_id, allow_none=True
        )
        if from_place_id == to_place_id:
            raise ValueError("Choose different source and destination places.")
        product = conn.execute(
            """
            SELECT id, pool_id, pack_factor
            FROM products WHERE id = ?
            """,
            (product_pk,),
        ).fetchone()
        if product is None:
            raise ValueError("Product not found.")
        base_product_pk = product["pool_id"] or product["id"]
        factor = _stock_unit_factor(conn, product_pk)
        if factor > 1 and abs(quantity - round(quantity)) > 1e-9:
            raise ValueError("Pack storage-place quantities must be whole packs.")
        base_quantity = quantity * factor
        total_quantity = _stock_balance(conn, base_product_pk, location_id)
        if from_place_id is None:
            placed_row = conn.execute(
                """
                SELECT COALESCE(SUM(b.quantity), 0) AS quantity
                FROM stock_place_balances b
                JOIN stock_storage_places p ON p.id = b.place_id
                WHERE p.location_id = ? AND b.product_pk = ?
                """,
                (location_id, base_product_pk),
            ).fetchone()
            available = total_quantity - float(placed_row["quantity"])
        else:
            available = _stock_place_quantity(
                conn, from_place_id, base_product_pk
            )
        if base_quantity > available + 1e-9:
            raise ValueError("Insufficient stock in the selected source place.")
        if from_place_id is not None:
            _change_stock_place_quantity(
                conn, from_place_id, base_product_pk, -base_quantity
            )
        if to_place_id is not None:
            _change_stock_place_quantity(
                conn, to_place_id, base_product_pk, base_quantity
            )
        cursor = conn.execute(
            """
            INSERT INTO stock_place_movements
                (location_id, product_pk, quantity, from_place_id,
                 to_place_id, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                location_id,
                base_product_pk,
                base_quantity,
                from_place_id,
                to_place_id,
                actor,
            ),
        )
        movement_id = cursor.lastrowid
        if movement_id is None:
            raise RuntimeError("The storage-place movement was not recorded.")
        conn.commit()
        return movement_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_stock_place_balances(location_id):
    conn = get_db_connection()
    try:
        location_id = _validated_stock_location_id(conn, location_id)
        rows = conn.execute(
            """
            SELECT b.place_id, p.name AS place_name, b.product_pk,
                   products.product_id, products.product_name, products.unit,
                   b.quantity, b.updated_at
            FROM stock_place_balances b
            JOIN stock_storage_places p ON p.id = b.place_id
            JOIN products ON products.id = b.product_pk
            WHERE p.location_id = ? AND p.active = 1 AND b.quantity > 0
            ORDER BY p.name COLLATE NOCASE, products.product_id
            """,
            (location_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def transfer_stock(
    product_pk,
    quantity,
    from_location_id,
    to_location_id,
    *,
    actor="",
    reference="",
    note="",
):
    quantity = _validated_stock_number(
        quantity, field_name="Transfer quantity", allow_zero=False
    )
    actor = str(actor or "").strip()
    reference = str(reference or "").strip()
    note = str(note or "").strip()
    if len(actor) > 120 or len(reference) > 120 or len(note) > 500:
        raise ValueError("Stock transfer details are too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        from_location_id = _validated_stock_location_id(conn, from_location_id)
        to_location_id = _validated_stock_location_id(conn, to_location_id)
        if from_location_id == to_location_id:
            raise ValueError("Choose two different stock locations.")
        product = conn.execute(
            "SELECT id, product_id, product_name, unit, generation FROM products WHERE id = ?",
            (product_pk,),
        ).fetchone()
        if product is None:
            raise ValueError("Product not found.")
        relation = conn.execute(
            "SELECT pool_id FROM products WHERE id = ?", (product_pk,)
        ).fetchone()
        base_product_pk = relation["pool_id"] or product_pk
        batch_allocations = _expiry_batch_allocations(
            conn,
            base_product_pk,
            from_location_id,
            quantity * _stock_unit_factor(conn, product_pk),
        )
        source_id, _ = _record_stock_movement(
            conn, product, -quantity, "location_transfer_out",
            reference, note, actor, location_id=from_location_id,
        )
        destination_id, _ = _record_stock_movement(
            conn, product, quantity, "location_transfer_in",
            reference, note, actor, location_id=to_location_id,
        )
        for batch_id, base_quantity in batch_allocations:
            conn.execute(
                """
                INSERT INTO stock_batch_balances
                    (batch_id, location_id, remaining_base_quantity)
                VALUES (?, ?, ?)
                ON CONFLICT(batch_id, location_id) DO UPDATE SET
                    remaining_base_quantity =
                        stock_batch_balances.remaining_base_quantity + excluded.remaining_base_quantity
                """,
                (batch_id, to_location_id, base_quantity),
            )
        conn.commit()
        return source_id, destination_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_stock_transfer(
    from_location_id,
    to_location_id,
    items,
    *,
    actor="",
    note="",
):
    actor = str(actor or "").strip()
    note = str(note or "").strip()
    if len(actor) > 120 or len(note) > 500:
        raise ValueError("Stock transfer details are too long.")
    if not isinstance(items, (list, tuple)):
        raise ValueError("Add at least one product to the stock transfer.")

    quantities_by_product = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each stock transfer line must be a product and quantity.")
        try:
            product_pk = int(item.get("product_pk"))
        except (TypeError, ValueError):
            raise ValueError("Choose a valid product for every transfer line.") from None
        quantity = _validated_stock_number(
            item.get("quantity"), field_name="Transfer quantity", allow_zero=False
        )
        quantities_by_product[product_pk] = (
            quantities_by_product.get(product_pk, 0.0) + quantity
        )
    if not quantities_by_product:
        raise ValueError("Add at least one product to the stock transfer.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        from_location_id = _validated_stock_location_id(conn, from_location_id)
        to_location_id = _validated_stock_location_id(conn, to_location_id)
        if from_location_id == to_location_id:
            raise ValueError("Choose two different stock locations.")
        products = []
        for product_pk, quantity in sorted(quantities_by_product.items()):
            product = conn.execute(
                """
                SELECT id, product_id, product_name, unit, generation, pool_id
                FROM products WHERE id = ?
                """,
                (product_pk,),
            ).fetchone()
            if product is None:
                raise ValueError("Product not found.")
            factor = _stock_unit_factor(conn, product_pk)
            if factor > 1 and abs(quantity - round(quantity)) > 1e-9:
                raise ValueError("Pack transfer quantities must be whole packs.")
            products.append((dict(product), quantity, product["pool_id"] or product_pk, factor))

        cursor = conn.execute(
            """
            INSERT INTO stock_transfers
                (transfer_code, from_location_id, to_location_id, status,
                 note, created_by)
            VALUES ('', ?, ?, 'pending', ?, ?)
            """,
            (from_location_id, to_location_id, note, actor),
        )
        transfer_id = cursor.lastrowid
        if transfer_id is None:
            raise RuntimeError("The stock transfer was created without an identifier.")
        transfer_code = f"TRF-{transfer_id:05d}"
        conn.execute(
            "UPDATE stock_transfers SET transfer_code = ? WHERE id = ?",
            (transfer_code, transfer_id),
        )
        for product, quantity, base_product_pk, factor in products:
            conn.execute(
                """
                INSERT INTO stock_transfer_items
                    (transfer_id, product_pk, product_generation, product_id,
                     product_name, unit, quantity, base_product_pk, pack_factor)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transfer_id,
                    product["id"],
                    product["generation"] or 1,
                    product["product_id"] or "",
                    product["product_name"] or "",
                    product["unit"] or "",
                    quantity,
                    base_product_pk,
                    factor,
                ),
            )
        conn.commit()
        return transfer_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_stock_transfers(location_ids=None):
    conn = get_db_connection()
    try:
        where_clause = ""
        params = []
        if location_ids is not None:
            allowed = sorted({int(location_id) for location_id in location_ids})
            if not allowed:
                return []
            placeholders = ", ".join("?" for _ in allowed)
            where_clause = (
                f"WHERE t.from_location_id IN ({placeholders}) "
                f"OR t.to_location_id IN ({placeholders})"
            )
            params.extend(allowed)
            params.extend(allowed)
        rows = conn.execute(
            f"""
            SELECT t.*, src.name AS from_location_name,
                   dst.name AS to_location_name,
                   COUNT(i.id) AS item_count
            FROM stock_transfers t
            JOIN stock_locations src ON src.id = t.from_location_id
            JOIN stock_locations dst ON dst.id = t.to_location_id
            LEFT JOIN stock_transfer_items i ON i.transfer_id = t.id
            {where_clause}
            GROUP BY t.id
            ORDER BY t.id DESC
            LIMIT 200
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_stock_transfer(transfer_id):
    conn = get_db_connection()
    try:
        transfer = conn.execute(
            """
            SELECT t.*, src.name AS from_location_name,
                   dst.name AS to_location_name
            FROM stock_transfers t
            JOIN stock_locations src ON src.id = t.from_location_id
            JOIN stock_locations dst ON dst.id = t.to_location_id
            WHERE t.id = ?
            """,
            (transfer_id,),
        ).fetchone()
        if transfer is None:
            return None, []
        items = conn.execute(
            """
            SELECT i.* FROM stock_transfer_items i
            WHERE i.transfer_id = ?
            ORDER BY i.product_id, i.id
            """,
            (transfer_id,),
        ).fetchall()
        return dict(transfer), [dict(item) for item in items]
    finally:
        conn.close()


def get_stock_transfer_shortages(transfer_id):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT s.*, i.product_id, i.product_name, i.unit
            FROM stock_transfer_shortages s
            JOIN stock_transfer_items i ON i.id = s.transfer_item_id
            WHERE i.transfer_id = ?
            ORDER BY s.id
            """,
            (transfer_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _transfer_batch_slice(allocations_json, offset, quantity):
    try:
        allocations = json.loads(allocations_json or "[]")
    except (TypeError, json.JSONDecodeError):
        raise ValueError("Stock transfer batch history is invalid.") from None
    if not isinstance(allocations, list):
        raise ValueError("Stock transfer batch history is invalid.")
    remaining_offset = offset
    remaining_quantity = quantity
    sliced = []
    for allocation in allocations:
        if not isinstance(allocation, list) or len(allocation) != 2:
            raise ValueError("Stock transfer batch history is invalid.")
        try:
            batch_id = int(allocation[0])
            batch_quantity = float(allocation[1])
        except (TypeError, ValueError):
            raise ValueError("Stock transfer batch history is invalid.") from None
        if (
            batch_id < 1
            or not math.isfinite(batch_quantity)
            or batch_quantity <= 0
        ):
            raise ValueError("Stock transfer batch history is invalid.")
        skipped = min(remaining_offset, batch_quantity)
        remaining_offset -= skipped
        available = batch_quantity - skipped
        taken = min(available, remaining_quantity)
        if taken > 1e-9:
            sliced.append((batch_id, taken))
            remaining_quantity -= taken
        if remaining_quantity <= 1e-9:
            break
    return sliced


def _add_transfer_batches(conn, allocations, location_id):
    for batch_id, quantity in allocations:
        if conn.execute(
            "SELECT 1 FROM purchase_receipt_batches WHERE id = ?", (batch_id,)
        ).fetchone() is None:
            raise ValueError("An expiry batch for this transfer no longer exists.")
        conn.execute(
            """
            INSERT INTO stock_batch_balances
                (batch_id, location_id, remaining_base_quantity)
            VALUES (?, ?, ?)
            ON CONFLICT(batch_id, location_id) DO UPDATE SET
                remaining_base_quantity =
                    stock_batch_balances.remaining_base_quantity + excluded.remaining_base_quantity
            """,
            (batch_id, location_id, quantity),
        )


def _stock_transfer_product(conn, item):
    product = conn.execute(
        """
        SELECT id, product_id, product_name, unit, generation, pool_id
        FROM products WHERE id = ?
        """,
        (item["product_pk"],),
    ).fetchone()
    if product is None or product["generation"] != item["product_generation"]:
        raise ValueError("A product in this transfer has changed.")
    base_product_pk = product["pool_id"] or product["id"]
    factor = _stock_unit_factor(conn, product["id"])
    if (
        base_product_pk != item["base_product_pk"]
        or abs(factor - item["pack_factor"]) > 1e-9
    ):
        raise ValueError("A product pack link in this transfer has changed.")
    return product


def act_on_stock_transfer(
    transfer_id,
    action,
    *,
    received_quantities=None,
    shortage_quantities=None,
    shortage_kind="loss",
    reason="",
    actor="",
):
    actions = {"loading", "send", "arrive", "shortage", "return", "cancel"}
    if action not in actions:
        raise ValueError("Choose a valid stock transfer action.")
    actor = str(actor or "").strip()
    reason = str(reason or "").strip()
    if len(actor) > 120 or len(reason) > 500:
        raise ValueError("Stock transfer action details are too long.")
    if action == "shortage" and shortage_kind not in {"damage", "loss", "expiry"}:
        raise ValueError("Choose a valid shortage classification.")
    if action == "shortage" and not reason:
        raise ValueError("A reason is required for transfer shortages.")

    received_quantities = received_quantities or {}
    shortage_quantities = shortage_quantities or {}
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        transfer = conn.execute(
            "SELECT * FROM stock_transfers WHERE id = ?", (transfer_id,)
        ).fetchone()
        if transfer is None:
            raise ValueError("Stock transfer not found.")
        items = conn.execute(
            """
            SELECT * FROM stock_transfer_items
            WHERE transfer_id = ? ORDER BY id
            """,
            (transfer_id,),
        ).fetchall()
        status = transfer["status"]

        if action == "cancel" and status == "pending":
            new_status = "cancelled"
        elif action == "return" and status == "pending":
            new_status = "returned"
        elif action == "loading" and status == "pending":
            for item in items:
                product = _stock_transfer_product(conn, item)
                allocations = _expiry_batch_allocations(
                    conn,
                    item["base_product_pk"],
                    transfer["from_location_id"],
                    item["quantity"] * item["pack_factor"],
                )
                _record_stock_movement(
                    conn,
                    product,
                    -item["quantity"],
                    "location_transfer_out",
                    transfer["transfer_code"],
                    transfer["note"],
                    actor,
                    location_id=transfer["from_location_id"],
                )
                conn.execute(
                    """
                    UPDATE stock_transfer_items
                    SET batch_allocations_json = ?
                    WHERE id = ?
                    """,
                    (json.dumps(allocations), item["id"]),
                )
            new_status = "loading"
        elif action == "send" and status == "loading":
            new_status = "transit"
        elif action == "arrive" and status in {"transit", "partial"}:
            parsed_quantities = {}
            for item in items:
                raw_quantity = received_quantities.get(item["id"], "")
                remaining = (
                    item["quantity"]
                    - item["received_quantity"]
                    - item["shortage_quantity"]
                )
                if raw_quantity in (None, ""):
                    quantity = remaining
                else:
                    quantity = _validated_stock_number(
                        raw_quantity,
                        field_name="Received quantity",
                    )
                if quantity > remaining + 1e-9:
                    raise ValueError("Received quantity exceeds the transfer remainder.")
                parsed_quantities[item["id"]] = min(quantity, remaining)
            if sum(parsed_quantities.values()) <= 0:
                raise ValueError("Enter at least one received quantity.")
            for item in items:
                quantity = parsed_quantities[item["id"]]
                if quantity <= 0:
                    continue
                product = _stock_transfer_product(conn, item)
                _record_stock_movement(
                    conn,
                    product,
                    quantity,
                    "location_transfer_in",
                    transfer["transfer_code"],
                    transfer["note"],
                    actor,
                    location_id=transfer["to_location_id"],
                )
                batch_offset = (
                    item["received_quantity"] + item["shortage_quantity"]
                ) * item["pack_factor"]
                _add_transfer_batches(
                    conn,
                    _transfer_batch_slice(
                        item["batch_allocations_json"],
                        batch_offset,
                        quantity * item["pack_factor"],
                    ),
                    transfer["to_location_id"],
                )
                conn.execute(
                    """
                    UPDATE stock_transfer_items
                    SET received_quantity = received_quantity + ?
                    WHERE id = ?
                    """,
                    (quantity, item["id"]),
                )
            refreshed = conn.execute(
                """
                SELECT quantity, received_quantity, shortage_quantity
                FROM stock_transfer_items WHERE transfer_id = ?
                """,
                (transfer_id,),
            ).fetchall()
            new_status = (
                "arrived"
                if all(
                    row["received_quantity"] + row["shortage_quantity"]
                    >= row["quantity"] - 1e-9
                    for row in refreshed
                )
                else "partial"
            )
        elif action == "shortage" and status in {"transit", "partial"}:
            parsed_quantities = {}
            for item in items:
                raw_quantity = shortage_quantities.get(item["id"], "")
                quantity = _validated_stock_number(
                    raw_quantity or 0,
                    field_name="Shortage quantity",
                )
                remaining = (
                    item["quantity"]
                    - item["received_quantity"]
                    - item["shortage_quantity"]
                )
                if quantity > remaining + 1e-9:
                    raise ValueError("Shortage quantity exceeds the transfer remainder.")
                parsed_quantities[item["id"]] = min(quantity, remaining)
            if sum(parsed_quantities.values()) <= 0:
                raise ValueError("Enter at least one shortage quantity.")
            for item in items:
                quantity = parsed_quantities[item["id"]]
                if quantity <= 0:
                    continue
                conn.execute(
                    """
                    UPDATE stock_transfer_items
                    SET shortage_quantity = shortage_quantity + ?
                    WHERE id = ?
                    """,
                    (quantity, item["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO stock_transfer_shortages
                        (transfer_item_id, quantity, kind, reason, created_by)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (item["id"], quantity, shortage_kind, reason, actor),
                )
            refreshed = conn.execute(
                """
                SELECT quantity, received_quantity, shortage_quantity
                FROM stock_transfer_items WHERE transfer_id = ?
                """,
                (transfer_id,),
            ).fetchall()
            new_status = (
                "arrived"
                if all(
                    row["received_quantity"] + row["shortage_quantity"]
                    >= row["quantity"] - 1e-9
                    for row in refreshed
                )
                else "partial"
            )
        elif action == "return" and status in {"loading", "transit", "partial"}:
            for item in items:
                remaining = (
                    item["quantity"]
                    - item["received_quantity"]
                    - item["shortage_quantity"]
                )
                if remaining <= 1e-9:
                    continue
                product = _stock_transfer_product(conn, item)
                _record_stock_movement(
                    conn,
                    product,
                    remaining,
                    "location_transfer_return",
                    transfer["transfer_code"],
                    reason or "Unreceived transfer quantity returned",
                    actor,
                    location_id=transfer["from_location_id"],
                )
                batch_offset = (
                    item["received_quantity"] + item["shortage_quantity"]
                ) * item["pack_factor"]
                _add_transfer_batches(
                    conn,
                    _transfer_batch_slice(
                        item["batch_allocations_json"],
                        batch_offset,
                        remaining * item["pack_factor"],
                    ),
                    transfer["from_location_id"],
                )
            new_status = "returned"
        else:
            raise ValueError(
                f"Action '{action}' is not valid while the transfer is {status}."
            )

        updated = conn.execute(
            """
            UPDATE stock_transfers
            SET status = ?,
                sent_at = CASE WHEN ? = 'transit' THEN CURRENT_TIMESTAMP ELSE sent_at END,
                arrived_at = CASE WHEN ? = 'arrived' THEN CURRENT_TIMESTAMP ELSE arrived_at END,
                returned_at = CASE WHEN ? = 'returned' THEN CURRENT_TIMESTAMP ELSE returned_at END
            WHERE id = ? AND status = ?
            """,
            (
                new_status,
                new_status,
                new_status,
                new_status,
                transfer_id,
                status,
            ),
        )
        if updated.rowcount != 1:
            raise ValueError("The stock transfer changed; reload it and retry.")
        conn.commit()
        return new_status
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_product_return_location(order_id=None):
    if order_id in ("", None):
        return 1
    try:
        order_id = int(order_id)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid order.") from None
    if order_id < 1:
        raise ValueError("Choose a valid order.")
    conn = get_db_connection()
    try:
        if conn.execute(
            "SELECT 1 FROM orders WHERE id = ?", (order_id,)
        ).fetchone() is None:
            raise ValueError("Order not found.")
        row = conn.execute(
            """
            SELECT stock_location_id
            FROM delivery_attempts
            WHERE order_id = ? AND result = 'delivered'
            ORDER BY id DESC
            LIMIT 1
            """,
            (order_id,),
        ).fetchone()
        return (
            _validated_stock_location_id(conn, row["stock_location_id"])
            if row is not None
            else 1
        )
    finally:
        conn.close()


def record_product_return(
    product_pk,
    quantity,
    kind,
    reason,
    amount=0,
    order_id=None,
    *,
    location_id=None,
    actor="",
):
    quantity = _validated_stock_number(
        quantity, field_name="Return quantity", allow_zero=False
    )
    amount = _validated_stock_number(amount, field_name="Return value")
    if kind not in {"good", "damaged"}:
        raise ValueError("Choose a valid return type.")
    reason = str(reason or "").strip()
    actor = str(actor or "").strip()
    if not reason:
        raise ValueError("A return or damage reason is required.")
    if len(reason) > 500 or len(actor) > 120:
        raise ValueError("Return details are too long.")
    if order_id in ("", None):
        order_id = None
    else:
        try:
            order_id = int(order_id)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid order.") from None
        if order_id < 1:
            raise ValueError("Choose a valid order.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        product = conn.execute(
            """
            SELECT id, product_id, product_name, unit, generation
            FROM products WHERE id = ?
            """,
            (product_pk,),
        ).fetchone()
        if product is None:
            raise ValueError("Product not found.")

        if order_id is not None:
            order = conn.execute(
                "SELECT id, status FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise ValueError("Order not found.")
            delivered = conn.execute(
                """
                SELECT COALESCE(SUM(dai.quantity), 0) AS quantity,
                       COUNT(DISTINCT da.id) AS attempts
                FROM order_items oi
                LEFT JOIN delivery_attempt_items dai ON dai.order_item_id = oi.id
                LEFT JOIN delivery_attempts da ON da.id = dai.attempt_id
                WHERE oi.order_id = ? AND oi.product_pk = ?
                  AND oi.product_generation = ?
                """,
                (order_id, product_pk, product["generation"]),
            ).fetchone()
            delivered_quantity = float(delivered["quantity"] or 0)
            if delivered["attempts"] == 0 and order["status"] == "Fulfilled":
                delivered_quantity = float(conn.execute(
                    """
                    SELECT COALESCE(SUM(quantity), 0) AS quantity
                    FROM order_items
                    WHERE order_id = ? AND product_pk = ?
                      AND product_generation = ?
                    """,
                    (order_id, product_pk, product["generation"]),
                ).fetchone()["quantity"] or 0)
            already_returned = conn.execute(
                """
                SELECT COALESCE(SUM(quantity), 0) AS quantity
                FROM product_returns
                WHERE order_id = ? AND product_pk = ?
                  AND product_generation = ?
                """,
                (order_id, product_pk, product["generation"]),
            ).fetchone()["quantity"]
            if delivered_quantity <= 0:
                raise ValueError("This order has no delivered quantity for the selected product.")
            if quantity + float(already_returned or 0) > delivered_quantity + 1e-9:
                raise ValueError("Return quantity cannot exceed the delivered quantity remaining.")
            delivery_location = conn.execute(
                """
                SELECT stock_location_id FROM delivery_attempts
                WHERE order_id = ? AND result = 'delivered'
                ORDER BY id DESC LIMIT 1
                """,
                (order_id,),
            ).fetchone()
            if delivery_location is not None:
                return_location_id = _validated_stock_location_id(
                    conn, delivery_location["stock_location_id"]
                )
            else:
                return_location_id = 1
            if location_id is not None and int(location_id) != return_location_id:
                raise ValueError(
                    "The return location must match the linked delivery location."
                )
            location_id = return_location_id
        else:
            location_id = (
                _validated_stock_location_id(conn, location_id)
                if location_id is not None
                else 1
            )

        cursor = conn.execute(
            """
            INSERT INTO product_returns
                (order_id, product_pk, product_generation, product_id, location_id,
                 product_name, unit, quantity, kind, reason, amount, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                product["id"],
                product["generation"],
                product["product_id"],
                location_id,
                product["product_name"],
                product["unit"] or "",
                quantity,
                kind,
                reason,
                amount,
                actor,
            ),
        )
        return_id = cursor.lastrowid
        if kind == "good":
            _record_stock_movement(
                conn,
                product,
                quantity,
                "return_good",
                f"RET-{return_id}",
                reason,
                actor,
                location_id=location_id,
            )
        conn.commit()
        return return_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_product_returns(limit=200, *, location_ids=None):
    conn = get_db_connection()
    try:
        where_clause = ""
        params = []
        if location_ids is not None:
            allowed_location_ids = sorted({int(value) for value in location_ids})
            if not allowed_location_ids:
                return []
            placeholders = ", ".join("?" for _ in allowed_location_ids)
            where_clause = f"WHERE r.location_id IN ({placeholders})"
            params.extend(allowed_location_ids)
        params.append(max(1, min(int(limit), 500)))
        rows = conn.execute(
            f"""
            SELECT r.*, o.outlet_name
            FROM product_returns r
            LEFT JOIN orders o ON o.id = r.order_id
            {where_clause}
            ORDER BY r.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_return_orders(*, location_ids=None):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT o.id, o.outlet_name, o.created_at,
                   COALESCE((
                       SELECT a.stock_location_id
                       FROM delivery_attempts a
                       WHERE a.order_id = o.id AND a.result = 'delivered'
                       ORDER BY a.id DESC LIMIT 1
                   ), 1) AS location_id
            FROM orders o
            WHERE o.status = 'Fulfilled'
               OR EXISTS (
                    SELECT 1 FROM delivery_attempts a
                    WHERE a.order_id = o.id AND a.result = 'delivered'
               )
            ORDER BY o.id DESC
            LIMIT 200
            """
        ).fetchall()
        orders = [dict(row) for row in rows]
        if location_ids is None:
            return orders
        allowed_location_ids = {int(value) for value in location_ids}
        return [
            order
            for order in orders
            if order["location_id"] in allowed_location_ids
        ]
    finally:
        conn.close()


def get_product_return_location_id(return_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT location_id FROM product_returns WHERE id = ?",
            (return_id,),
        ).fetchone()
        return row["location_id"] if row else None
    finally:
        conn.close()


def check_product_return(return_id, *, actor=""):
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Finance checker name is too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            UPDATE product_returns
            SET status = 'checked', checked_by = ?, checked_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'recorded'
            """,
            (actor, return_id),
        )
        if cursor.rowcount == 0:
            exists = conn.execute(
                "SELECT status FROM product_returns WHERE id = ?", (return_id,)
            ).fetchone()
            if exists is None:
                raise ValueError("Return record not found.")
            raise ValueError("Return record has already been checked.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_inventory_products(location_id=1):
    conn = get_db_connection()
    location_id = _validated_stock_location_id(conn, location_id)
    rows = conn.execute("""
        SELECT p.id, p.product_id, p.product_name, p.unit, p.category, p.supplier,
               p.status, p.pool_id, p.pack_factor,
               base.product_id AS base_product_id,
               base.product_name AS base_product_name,
               CASE WHEN p.pool_id IS NOT NULL AND p.pool_id != p.id
                    THEN CAST(COALESCE(b.quantity, 0) / p.pack_factor AS INTEGER)
                    ELSE COALESCE(b.quantity, 0) END AS quantity,
               CASE WHEN p.pool_id IS NOT NULL AND p.pool_id != p.id
                    THEN CAST(COALESCE(d.quantity, 0) / p.pack_factor AS INTEGER)
                    ELSE COALESCE(d.quantity, 0) END AS display_quantity,
               b.quantity AS pool_quantity, b.updated_at,
               (SELECT COUNT(*) FROM products member
                WHERE member.pool_id = p.id AND member.id != p.id) AS pack_count
        FROM products p
        LEFT JOIN products base ON base.id = COALESCE(p.pool_id, p.id)
        LEFT JOIN stock_balances b
          ON b.product_pk = COALESCE(p.pool_id, p.id) AND b.location_id = ?
        LEFT JOIN stock_display_balances d
          ON d.product_pk = COALESCE(p.pool_id, p.id) AND d.location_id = ?
        ORDER BY p.product_name COLLATE NOCASE, p.product_id
    """, (location_id, location_id)).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_product_pack_info(product_pk):
    conn = get_db_connection()
    product = conn.execute(
        "SELECT id, pool_id, pack_factor FROM products WHERE id = ?",
        (product_pk,),
    ).fetchone()
    if product is None:
        conn.close()
        return None

    is_pack = bool(product["pool_id"] and product["pool_id"] != product["id"])
    base = None
    members = []
    available_packs = 0
    if is_pack:
        base_row = conn.execute(
            "SELECT id, product_id, product_name, unit FROM products WHERE id = ?",
            (product["pool_id"],),
        ).fetchone()
        base = dict(base_row) if base_row else None
        pool_quantity = _stock_balance(conn, product["pool_id"])
        available_packs = int(pool_quantity / (product["pack_factor"] or 1))
    else:
        members = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, product_id, product_name, unit, pack_factor
                FROM products WHERE pool_id = ? AND id != ?
                ORDER BY product_id
                """,
                (product_pk, product_pk),
            ).fetchall()
        ]

    candidates = []
    if not is_pack and not members:
        candidates = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, product_id, product_name, unit
                FROM products
                WHERE id != ? AND (pool_id IS NULL OR pool_id = id)
                ORDER BY product_id
                """,
                (product_pk,),
            ).fetchall()
        ]
    conn.close()
    return {
        "is_pack": is_pack,
        "factor": product["pack_factor"] or 1,
        "base": base,
        "members": members,
        "candidates": candidates,
        "available_packs": available_packs,
    }


def _insert_pack_transfer_movement(conn, product, delta, balance_after,
                                  movement_type, reference, note, actor,
                                  location_id=1):
    conn.execute(
        """
        INSERT INTO stock_movements
            (product_pk, product_id, product_name, unit, generation, location_id, delta,
             balance_after, movement_type, reference, note, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            product["id"],
            product["product_id"],
            product["product_name"],
            product["unit"] or "",
            product["generation"] or 1,
            location_id,
            delta,
            balance_after,
            movement_type,
            reference,
            note,
            actor,
        ),
    )


def set_product_pack_link(pack_product_pk, base_product_pk, factor, *, actor=""):
    factor = _validated_stock_number(
        factor, field_name="Pack factor", allow_zero=False
    )
    if factor <= 1:
        raise ValueError("Pack factor must be greater than 1.")
    if pack_product_pk == base_product_pk:
        raise ValueError("A product cannot be linked as its own pack.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pack = conn.execute(
            "SELECT * FROM products WHERE id = ?", (pack_product_pk,)
        ).fetchone()
        base = conn.execute(
            "SELECT * FROM products WHERE id = ?", (base_product_pk,)
        ).fetchone()
        if pack is None or base is None:
            raise ValueError("Choose two existing products.")
        if pack["pool_id"] and pack["pool_id"] != pack["id"]:
            raise ValueError("This product is already linked as a pack.")
        if base["pool_id"] and base["pool_id"] != base["id"]:
            raise ValueError("Choose a base product that is not itself a pack.")
        if conn.execute(
            "SELECT 1 FROM products WHERE pool_id = ? AND id != ? LIMIT 1",
            (pack_product_pk, pack_product_pk),
        ).fetchone():
            raise ValueError("A product with linked packs cannot become a pack.")
        if conn.execute(
            "SELECT 1 FROM stock_counts WHERE status = 'draft' LIMIT 1"
        ).fetchone():
            raise ValueError("Finish or delete draft stock counts before changing pack links.")
        _ensure_stock_is_unplaced_for_pack_change(
            conn, (pack_product_pk, base_product_pk)
        )

        conn.execute(
            "UPDATE products SET pool_id = ?, pack_factor = ? WHERE id = ?",
            (base_product_pk, factor, pack_product_pk),
        )
        for location in conn.execute(
            "SELECT id FROM stock_locations ORDER BY id"
        ).fetchall():
            location_id = location["id"]
            base_quantity = _stock_balance(conn, base_product_pk, location_id)
            pack_quantity = _stock_balance(conn, pack_product_pk, location_id)
            if abs(pack_quantity - round(pack_quantity)) > 1e-9:
                raise ValueError(
                    f"Resolve fractional pack stock at location {location_id} before linking products."
                )
            new_pool_quantity = base_quantity + pack_quantity * factor
            if not math.isfinite(new_pool_quantity):
                raise ValueError("Pack link produces an invalid stock balance.")
            conn.execute(
                """
                INSERT INTO stock_balances (product_pk, location_id, quantity, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(product_pk, location_id) DO UPDATE SET
                    quantity = excluded.quantity,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (base_product_pk, location_id, new_pool_quantity),
            )
            conn.execute(
                """
                INSERT INTO stock_balances (product_pk, location_id, quantity, updated_at)
                VALUES (?, ?, 0, CURRENT_TIMESTAMP)
                ON CONFLICT(product_pk, location_id) DO UPDATE SET
                    quantity = 0,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (pack_product_pk, location_id),
            )
            if pack_quantity > 0:
                _insert_pack_transfer_movement(
                    conn, base, pack_quantity * factor, new_pool_quantity,
                    "pack_link", pack["product_id"],
                    f"Linked {pack_quantity:g} packs ({factor:g} base units each).",
                    str(actor or "").strip()[:120],
                    location_id,
                )
                _insert_pack_transfer_movement(
                    conn, pack, -pack_quantity, 0,
                    "pack_link", base["product_id"],
                    f"Stock transferred to base product {base['product_id']}.",
                    str(actor or "").strip()[:120],
                    location_id,
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def unlink_product_pack(pack_product_pk, packs, *, actor="", location_id=1):
    try:
        number = float(packs)
        if (
            isinstance(packs, bool)
            or not math.isfinite(number)
            or number != int(number)
            or number < 0
        ):
            raise ValueError
        pack_count = int(number)
    except (OverflowError, TypeError, ValueError):
        raise ValueError("Enter a non-negative whole-pack count.") from None

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        pack = conn.execute(
            "SELECT * FROM products WHERE id = ?", (pack_product_pk,)
        ).fetchone()
        if pack is None or not pack["pool_id"] or pack["pool_id"] == pack["id"]:
            raise ValueError("This product is not linked as a pack.")
        if conn.execute(
            "SELECT 1 FROM stock_counts WHERE status = 'draft' LIMIT 1"
        ).fetchone():
            raise ValueError("Finish or delete draft stock counts before changing pack links.")
        base = conn.execute(
            "SELECT * FROM products WHERE id = ?", (pack["pool_id"],)
        ).fetchone()
        if base is None:
            raise ValueError("The base product for this pack no longer exists.")
        _ensure_stock_is_unplaced_for_pack_change(conn, (base["id"],))
        factor = float(pack["pack_factor"] or 1)
        base_quantity = _stock_balance(conn, base["id"], location_id)
        if pack_count > int(base_quantity / factor):
            raise ValueError("There are not enough base units to unlink that many full packs.")
        transfer_quantity = pack_count * factor
        remaining_quantity = base_quantity - transfer_quantity
        if abs(remaining_quantity) < 1e-9:
            remaining_quantity = 0.0

        conn.execute(
            "UPDATE products SET pool_id = NULL, pack_factor = 1 WHERE id = ?",
            (pack_product_pk,),
        )
        conn.execute(
            "UPDATE stock_balances SET quantity = ?, updated_at = CURRENT_TIMESTAMP WHERE product_pk = ? AND location_id = ?",
            (remaining_quantity, base["id"], location_id),
        )
        conn.execute(
            """
            INSERT INTO stock_balances (product_pk, location_id, quantity, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_pk, location_id) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = CURRENT_TIMESTAMP
            """,
            (pack_product_pk, location_id, pack_count),
        )
        if pack_count > 0:
            _insert_pack_transfer_movement(
                conn, base, -transfer_quantity, remaining_quantity,
                "pack_unlink", pack["product_id"],
                f"Unlinked {pack_count} full packs.",
                str(actor or "").strip()[:120],
                location_id,
            )
            _insert_pack_transfer_movement(
                conn, pack, pack_count, pack_count,
                "pack_unlink", base["product_id"],
                f"Stock separated from base product {base['product_id']}.",
                str(actor or "").strip()[:120],
                location_id,
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_stock_movements(product_pk=None, limit=200, *, location_id=1):
    conn = get_db_connection()
    location_id = _validated_stock_location_id(conn, location_id)
    query = "SELECT * FROM stock_movements WHERE location_id = ?"
    args = [location_id]
    if product_pk is not None:
        query += " AND product_pk = ?"
        args.append(product_pk)
    query += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(query, args).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def create_stock_count(actor="", count_date=None, *, location_id=1):
    count_date = count_date or date.today().isoformat()
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        conn.execute(
            "INSERT INTO stock_counts (count_date, location_id, created_by) VALUES (?, ?, ?)",
            (count_date, location_id, str(actor or "").strip()[:120]),
        )
        count_id = conn.execute(
            "SELECT last_insert_rowid() AS id"
        ).fetchone()["id"]
        products = conn.execute("""
            SELECT p.id, p.product_id, p.product_name, p.unit, p.generation,
                   COALESCE(b.quantity, 0) AS quantity
            FROM products p
            LEFT JOIN stock_balances b
              ON b.product_pk = p.id AND b.location_id = ?
            WHERE p.pool_id IS NULL OR p.pool_id = p.id
            ORDER BY p.product_id
        """, (location_id,)).fetchall()
        conn.executemany(
            """
            INSERT INTO stock_count_lines
                (count_id, product_pk, product_id, product_name, generation,
                 unit, book_quantity)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    count_id,
                    product["id"],
                    product["product_id"],
                    product["product_name"],
                    product["generation"] or 1,
                    product["unit"] or "",
                    product["quantity"],
                )
                for product in products
            ],
        )
        conn.commit()
        return count_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_stock_counts():
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT c.*, sl.name AS location_name,
               COUNT(cl.id) AS line_count,
               SUM(CASE WHEN cl.counted_quantity IS NOT NULL THEN 1 ELSE 0 END) AS counted_count
        FROM stock_counts c
        LEFT JOIN stock_count_lines cl ON cl.count_id = c.id
        LEFT JOIN stock_locations sl ON sl.id = c.location_id
        GROUP BY c.id
        ORDER BY c.id DESC
    """).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_stock_count(count_id):
    conn = get_db_connection()
    count = conn.execute(
        """
        SELECT c.*, l.name AS location_name
        FROM stock_counts c
        JOIN stock_locations l ON l.id = c.location_id
        WHERE c.id = ?
        """,
        (count_id,),
    ).fetchone()
    if count is None:
        conn.close()
        return None, []
    lines = conn.execute("""
        SELECT l.*, COALESCE(b.quantity, 0) AS current_quantity,
               (SELECT COUNT(*) FROM products member
                WHERE member.pool_id = l.product_pk
                  AND member.id != l.product_pk) AS pack_count
        FROM stock_count_lines l
        LEFT JOIN stock_balances b
          ON b.product_pk = l.product_pk
         AND b.location_id = (SELECT location_id FROM stock_counts WHERE id = l.count_id)
        WHERE l.count_id = ?
        ORDER BY l.product_id
    """, (count_id,)).fetchall()
    conn.close()
    return dict(count), [dict(line) for line in lines]


def save_stock_count(count_id, counts):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute(
            "SELECT status, location_id FROM stock_counts WHERE id = ?", (count_id,)
        ).fetchone()
        if count is None:
            raise ValueError("Stock count not found.")
        if count["status"] != "draft":
            raise ValueError("Approved stock counts cannot be changed.")
        lines = conn.execute(
            "SELECT id FROM stock_count_lines WHERE count_id = ?", (count_id,)
        ).fetchall()
        valid_line_ids = {line["id"] for line in lines}
        if set(counts) != valid_line_ids:
            raise ValueError("The submitted count does not match this stock count.")
        for line_id, raw_quantity in counts.items():
            quantity = (
                None
                if raw_quantity is None or str(raw_quantity).strip() == ""
                else _validated_stock_number(
                    raw_quantity, field_name="Counted quantity", allow_zero=True
                )
            )
            conn.execute(
                "UPDATE stock_count_lines SET counted_quantity = ? WHERE id = ?",
                (quantity, line_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def approve_stock_count(count_id, actor=""):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute(
            "SELECT status, location_id FROM stock_counts WHERE id = ?", (count_id,)
        ).fetchone()
        if count is None:
            raise ValueError("Stock count not found.")
        if count["status"] != "draft":
            raise ValueError("This stock count is already approved.")
        lines = conn.execute(
            "SELECT * FROM stock_count_lines WHERE count_id = ? ORDER BY product_id",
            (count_id,),
        ).fetchall()
        if not lines:
            raise ValueError("This stock count has no products to approve.")
        if any(line["counted_quantity"] is None for line in lines):
            raise ValueError(
                "Enter a counted quantity for every product before approval."
            )

        for line in lines:
            product = conn.execute(
                "SELECT id, product_id, product_name, unit, generation FROM products WHERE id = ?",
                (line["product_pk"],),
            ).fetchone()
            if product is None or product["generation"] != line["generation"]:
                raise ValueError(
                    f"{line['product_id']} changed or was removed after this count began."
                )
            delta = line["counted_quantity"] - _stock_balance(
                conn, line["product_pk"], count["location_id"]
            )
            if abs(delta) > 1e-9:
                _record_stock_movement(
                    conn,
                    product,
                    delta,
                    "count_adjustment",
                    f"COUNT-{count_id}",
                    "Approved physical stock count",
                    str(actor or "").strip()[:120],
                    location_id=count["location_id"],
                )
        conn.execute(
            """
            UPDATE stock_counts
            SET status = 'approved', approved_by = ?, approved_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (str(actor or "").strip()[:120], count_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_stock_count(count_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute(
            "SELECT status FROM stock_counts WHERE id = ?", (count_id,)
        ).fetchone()
        if count is None:
            raise ValueError("Stock count not found.")
        if count["status"] != "draft":
            raise ValueError("Approved stock counts cannot be deleted.")
        conn.execute("DELETE FROM stock_count_lines WHERE count_id = ?", (count_id,))
        conn.execute("DELETE FROM stock_counts WHERE id = ?", (count_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _demand_buy_list_rows(conn, day=None):
    demand_sql = """
        SELECT oi.product_pk, SUM(oi.quantity) AS quantity
        FROM order_items oi
        JOIN orders o ON o.id = oi.order_id
        JOIN products p ON p.id = oi.product_pk
        WHERE o.status = 'New'
          AND (oi.product_generation IS NULL
               OR oi.product_generation = p.generation)
    """
    demand_params = []
    if day:
        demand_sql += " AND substr(o.created_at, 1, 10) = ?"
        demand_params.append(day)
    demand_sql += " GROUP BY oi.product_pk"
    demand_by_product = {
        row["product_pk"]: float(row["quantity"] or 0)
        for row in conn.execute(demand_sql, demand_params).fetchall()
    }

    incoming_by_product = {
        row["product_pk"]: float(row["quantity"] or 0)
        for row in conn.execute(
            """
            SELECT l.product_pk,
                   SUM(
                       MAX(
                           0,
                           CASE WHEN r.status = 'closed'
                                THEN COALESCE(receipts.ordered, 0)
                                ELSE MAX(
                                    0,
                                    l.quantity - COALESCE(l.cancelled_quantity, 0)
                                ) END
                           - COALESCE(receipts.received, 0)
                       )
                   ) AS quantity
            FROM purchase_request_lines l
            JOIN purchase_requests r ON r.id = l.request_id
            LEFT JOIN (
                SELECT i.request_line_id,
                       SUM(i.ordered_quantity - COALESCE(i.cancelled_quantity, 0)) AS ordered,
                       SUM(i.received_quantity) AS received
                FROM purchase_order_items i
                JOIN purchase_orders p ON p.id = i.purchase_order_id
                WHERE p.status != 'cancelled'
                  AND i.request_line_id IS NOT NULL
                GROUP BY i.request_line_id
            ) receipts ON receipts.request_line_id = l.id
            WHERE r.status IN ('open', 'partial', 'closed')
            GROUP BY l.product_pk
            """
        ).fetchall()
    }
    stock_by_pool = {
        row["product_pk"]: float(row["quantity"] or 0)
        for row in conn.execute(
            "SELECT product_pk, SUM(quantity) AS quantity FROM stock_balances GROUP BY product_pk"
        ).fetchall()
    }
    products = [
        dict(row)
        for row in conn.execute(
            """
            SELECT id, product_id, product_name, unit, supplier, generation,
                   pool_id, pack_factor
            FROM products
            ORDER BY product_id COLLATE NOCASE, id
            """
        ).fetchall()
    ]
    families = {}
    for product in products:
        product_pk = product["id"]
        factor = (
            float(product["pack_factor"] or 1)
            if product["pool_id"] and product["pool_id"] != product_pk
            else 1.0
        )
        if factor <= 0 or not math.isfinite(factor):
            factor = 1.0
        pool_id = product["pool_id"] or product_pk
        product["factor"] = factor
        product["pool_id"] = pool_id
        product["demand"] = demand_by_product.get(product_pk, 0.0)
        product["on_order"] = incoming_by_product.get(product_pk, 0.0)
        product["family_need_base"] = max(
            0.0, product["demand"] - product["on_order"]
        ) * factor
        families.setdefault(pool_id, []).append(product)

    results = []
    for pool_id, family in families.items():
        stock_left = max(0.0, stock_by_pool.get(pool_id, 0.0))
        for product in family:
            cover_base = min(product["family_need_base"], stock_left)
            stock_left -= cover_base
            product_pk = product["id"]
            product["need"] = max(
                0.0, (product["family_need_base"] - cover_base)
                / product["factor"]
            )
            product["stock"] = cover_base / product["factor"]
            product["on_hand"] = (
                stock_by_pool.get(pool_id, 0.0) / product["factor"]
            )
            if product["demand"] > 0 or product["on_order"] > 0:
                results.append(product)
    return results


def get_demand_buy_list(day=None):
    if day:
        try:
            if date.fromisoformat(str(day)).isoformat() != str(day):
                raise ValueError
        except ValueError:
            raise ValueError("Choose a valid demand date.") from None
    conn = get_db_connection()
    try:
        rows = _demand_buy_list_rows(conn, day)
        return [
            {
                **row,
                "supplier": str(row["supplier"] or "").strip() or "Unknown",
            }
            for row in rows
        ]
    finally:
        conn.close()


def _purchase_request_lines(conn, request_id):
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT l.*,
                   COALESCE(p.base_price, 0) AS current_base_price,
                   COALESCE(l.cancelled_quantity, 0) AS cancelled_quantity,
                   COALESCE(orders.ordered, 0) AS ordered_quantity,
                   COALESCE(orders.received, 0) AS received_quantity,
                   COALESCE(shipments.shipped, 0) AS shipped_quantity,
                   COALESCE(orders.purchase_orders, '') AS purchase_orders,
                   COALESCE(orders.purchase_order_ids, '') AS purchase_order_ids,
                   MAX(0, l.quantity - COALESCE(l.cancelled_quantity, 0)
                       - COALESCE(orders.ordered, 0))
                       AS available_to_order,
                   MAX(0, l.quantity - COALESCE(l.cancelled_quantity, 0)
                       - MAX(COALESCE(orders.received, 0),
                             COALESCE(shipments.shipped, 0)))
                       AS remaining_quantity
            FROM purchase_request_lines l
            LEFT JOIN products p
              ON p.id = l.product_pk AND p.generation = l.product_generation
            LEFT JOIN (
                SELECT i.request_line_id,
                       SUM(i.ordered_quantity - COALESCE(i.cancelled_quantity, 0)) AS ordered,
                       SUM(i.received_quantity) AS received,
                       GROUP_CONCAT(DISTINCT p.order_code) AS purchase_orders,
                       GROUP_CONCAT(DISTINCT p.id) AS purchase_order_ids
                FROM purchase_order_items i
                JOIN purchase_orders p ON p.id = i.purchase_order_id
                WHERE p.status != 'cancelled'
                  AND i.request_line_id IS NOT NULL
                GROUP BY i.request_line_id
            ) orders ON orders.request_line_id = l.id
            LEFT JOIN (
                SELECT si.request_line_id, SUM(si.quantity) AS shipped
                FROM purchase_request_shipment_lines si
                JOIN purchase_request_shipments s ON s.id = si.shipment_id
                GROUP BY si.request_line_id
            ) shipments ON shipments.request_line_id = l.id
            WHERE l.request_id = ?
            ORDER BY l.product_id COLLATE NOCASE
            """,
            (request_id,),
        ).fetchall()
    ]


def _purchase_request_snapshot(conn, request_id):
    request = conn.execute(
        """
        SELECT r.*, COUNT(l.id) AS line_count,
               COALESCE(SUM(
                   MAX(0, l.quantity - COALESCE(l.cancelled_quantity, 0))
               ), 0) AS requested_quantity
        FROM purchase_requests r
        LEFT JOIN purchase_request_lines l ON l.request_id = r.id
        WHERE r.id = ?
        GROUP BY r.id
        """,
        (request_id,),
    ).fetchone()
    if request is None:
        return None
    result = dict(request)
    result["items"] = _purchase_request_lines(conn, request_id)
    shipment_rows = conn.execute(
        """
        SELECT s.*, l.id AS request_line_id, l.product_id, l.product_name,
               l.unit, si.quantity
        FROM purchase_request_shipments s
        JOIN purchase_request_shipment_lines si ON si.shipment_id = s.id
        JOIN purchase_request_lines l ON l.id = si.request_line_id
        WHERE s.request_id = ?
        ORDER BY s.shipment_date, s.id, l.product_name COLLATE NOCASE
        """,
        (request_id,),
    ).fetchall()
    shipments = {}
    for row in shipment_rows:
        shipment = shipments.setdefault(
            row["id"],
            {
                "id": row["id"],
                "shipment_date": row["shipment_date"],
                "transport_method": row["transport_method"],
                "transport_detail": row["transport_detail"],
                "note": row["note"],
                "created_by": row["created_by"],
                "created_at": row["created_at"],
                "items": [],
            },
        )
        shipment["items"].append({
            "request_line_id": row["request_line_id"],
            "product_id": row["product_id"],
            "product_name": row["product_name"],
            "unit": row["unit"],
            "quantity": row["quantity"],
        })
    result["shipments"] = list(shipments.values())
    result["cancellations"] = [
        dict(row)
        for row in conn.execute(
            """
            SELECT c.id, c.quantity, c.reason, c.created_by, c.created_at,
                   l.product_id, l.product_name, l.unit,
                   COALESCE((
                       SELECT SUM(pc.quantity)
                       FROM purchase_order_line_cancellations pc
                       WHERE pc.cancellation_id = c.id
                   ), 0) AS linked_order_quantity
            FROM purchase_request_line_cancellations c
            JOIN purchase_request_lines l ON l.id = c.request_line_id
            WHERE c.request_id = ?
            ORDER BY c.created_at, c.id
            """,
            (request_id,),
        ).fetchall()
    ]
    result["direct_adjustments"] = []
    result["direct_returns"] = []
    result["direct_return_lines"] = []
    result["direct_purchase_orders"] = []
    if result["kind"] == "direct":
        result["direct_purchase_orders"] = [
            dict(row)
            for row in conn.execute(
                """
                SELECT p.id, p.order_code, p.order_date, p.status,
                       p.location_id, s.id AS settlement_id
                FROM purchase_orders p
                LEFT JOIN supplier_settlements s
                  ON s.purchase_order_id = p.id
                WHERE p.request_id = ?
                ORDER BY p.id
                """,
                (request_id,),
            ).fetchall()
        ]
        result["direct_adjustments"] = [
            dict(row)
            for row in conn.execute(
                """
                SELECT a.*, p.order_code,
                       sa.id AS settlement_adjustment_id
                FROM purchase_request_adjustments a
                JOIN purchase_orders p ON p.id = a.purchase_order_id
                LEFT JOIN supplier_settlement_adjustments sa
                  ON sa.source_request_adjustment_id = a.id
                WHERE a.request_id = ?
                ORDER BY a.adjustment_date, a.id
                """,
                (request_id,),
            ).fetchall()
        ]
        result["direct_returns"] = [
            dict(row)
            for row in conn.execute(
                """
                SELECT r.*, p.order_code,
                       sr.return_code AS settlement_return_code
                FROM purchase_request_returns r
                JOIN purchase_orders p ON p.id = r.purchase_order_id
                LEFT JOIN supplier_returns sr
                  ON sr.source_request_return_id = r.id
                WHERE r.request_id = ?
                ORDER BY r.return_date, r.id
                """,
                (request_id,),
            ).fetchall()
        ]
        result["direct_return_lines"] = [
            dict(row)
            for row in conn.execute(
                """
                SELECT i.id AS purchase_order_item_id, i.purchase_order_id,
                       p.order_code, p.order_date, p.location_id,
                       locations.name AS location_name, i.product_pk,
                       i.product_id, i.product_name, i.unit, i.generation,
                       i.received_quantity, s.id AS settlement_id,
                       MAX(
                           0,
                           i.received_quantity
                           - COALESCE(direct_returns.quantity, 0)
                           - COALESCE(settlement_returns.quantity, 0)
                       ) AS returnable_quantity
                FROM purchase_order_items i
                JOIN purchase_orders p ON p.id = i.purchase_order_id
                LEFT JOIN supplier_settlements s
                  ON s.purchase_order_id = p.id
                LEFT JOIN stock_locations locations ON locations.id = p.location_id
                LEFT JOIN (
                    SELECT purchase_order_item_id, SUM(quantity) AS quantity
                    FROM purchase_request_returns
                    GROUP BY purchase_order_item_id
                ) direct_returns
                  ON direct_returns.purchase_order_item_id = i.id
                LEFT JOIN (
                    SELECT purchase_order_id, product_pk, SUM(quantity) AS quantity
                    FROM supplier_returns
                    WHERE source_request_return_id IS NULL
                    GROUP BY purchase_order_id, product_pk
                ) settlement_returns
                  ON settlement_returns.purchase_order_id = p.id
                 AND settlement_returns.product_pk = i.product_pk
                WHERE p.request_id = ? AND p.status != 'cancelled'
                  AND i.received_quantity > 0
                ORDER BY p.id, i.product_name COLLATE NOCASE
                """,
                (request_id,),
            ).fetchall()
        ]
    result["received_quantity"] = sum(
        float(line["received_quantity"] or 0) for line in result["items"]
    )
    result["ordered_quantity"] = sum(
        float(line["ordered_quantity"] or 0) for line in result["items"]
    )
    if result["status"] in {"open", "partial", "closed"}:
        if result["requested_quantity"] > 0 and (
            result["received_quantity"] >= result["requested_quantity"] - 1e-9
        ):
            result["status"] = "done"
        elif result["status"] != "closed" and result["received_quantity"] > 1e-9:
            result["status"] = "partial"
        elif result["status"] != "closed":
            result["status"] = "open"
    return result


def get_purchase_request(request_id):
    conn = get_db_connection()
    try:
        return _purchase_request_snapshot(conn, request_id)
    finally:
        conn.close()


def add_purchase_request_adjustment(
    request_id,
    purchase_order_id,
    adjustment_date,
    amount,
    reason,
    *,
    actor="",
    submission_token=None,
):
    reason = str(reason or "").strip()
    actor = str(actor or "").strip()[:120]
    try:
        adjustment = float(str(amount or "").replace(",", "").strip())
    except (TypeError, ValueError):
        raise ValueError("Enter a valid adjustment amount.") from None
    try:
        day = date.fromisoformat(str(adjustment_date or "").strip())
    except ValueError:
        raise ValueError("Choose a valid adjustment date.") from None
    if day.isoformat() != str(adjustment_date or "").strip() or day > date.today():
        raise ValueError("Choose a valid adjustment date not in the future.")
    if not math.isfinite(adjustment) or abs(adjustment) > 1_000_000_000 or abs(adjustment) <= 1e-9:
        raise ValueError("Enter a non-zero valid adjustment amount.")
    if not reason or len(reason) > 500:
        raise ValueError("Enter an adjustment reason (500 characters or fewer).")
    token = str(submission_token or uuid.uuid4().hex).strip()
    if not token or len(token) > 80:
        raise ValueError("Invalid adjustment form token.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            """
            SELECT r.kind, p.order_date, p.status
            FROM purchase_requests r
            JOIN purchase_orders p ON p.request_id = r.id
            WHERE r.id = ? AND p.id = ?
            """,
            (request_id, purchase_order_id),
        ).fetchone()
        if order is None or order["kind"] != "direct":
            raise ValueError("Direct supplier request purchase order not found.")
        if order["status"] == "cancelled":
            raise ValueError("Cancelled purchase orders cannot be adjusted.")
        if day < date.fromisoformat(order["order_date"]):
            raise ValueError("Adjustment date cannot be before the purchase order date.")
        if conn.execute(
            "SELECT 1 FROM supplier_settlements WHERE purchase_order_id = ?",
            (purchase_order_id,),
        ).fetchone():
            raise ValueError("Use the existing supplier settlement to adjust this order.")
        values = conn.execute(
            """
            SELECT
                COALESCE(SUM(
                    (i.ordered_quantity - i.cancelled_quantity) * i.unit_cost
                ), 0) AS order_total,
                COALESCE(SUM(
                    i.received_quantity * COALESCE(product.actual_base, i.unit_cost)
                ), 0) AS accepted_value
            FROM purchase_order_items i
            LEFT JOIN products product ON product.id = i.product_pk
            WHERE i.purchase_order_id = ?
            """,
            (purchase_order_id,),
        ).fetchone()
        returned_value = conn.execute(
            """
            SELECT COALESCE(SUM(quantity * cost), 0) AS amount
            FROM supplier_returns
            WHERE purchase_order_id = ? AND source_request_return_id IS NULL
            """,
            (purchase_order_id,),
        ).fetchone()["amount"]
        returned_value += conn.execute(
            """
            SELECT COALESCE(SUM(quantity * cost), 0) AS amount
            FROM purchase_request_returns WHERE purchase_order_id = ?
            """,
            (purchase_order_id,),
        ).fetchone()["amount"]
        existing_adjustment = conn.execute(
            """
            SELECT COALESCE(SUM(amount), 0) AS amount
            FROM purchase_request_adjustments WHERE purchase_order_id = ?
            """,
            (purchase_order_id,),
        ).fetchone()["amount"]
        cap = (
            max(0.0, float(values["accepted_value"] or 0) - returned_value)
            if order["status"] == "received"
            else float(values["order_total"] or 0)
        )
        base_payable = max(
            0.0,
            float(values["accepted_value"] or 0)
            - returned_value,
        )
        cumulative = float(existing_adjustment or 0) + adjustment
        if cumulative < -base_payable - 0.005 or cumulative > cap + 0.005:
            raise ValueError(
                "The cumulative adjustment cannot reduce payable below zero "
                "or exceed the purchase value."
            )
        conn.execute(
            """
            INSERT INTO purchase_request_adjustments
                (request_id, purchase_order_id, adjustment_date, amount, reason,
                 created_by, submission_token)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                purchase_order_id,
                day.isoformat(),
                adjustment,
                reason,
                actor,
                token,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "submission_token" in str(exc):
            raise ValueError("This adjustment form was already submitted.") from None
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_purchase_request_return(
    request_id,
    purchase_order_item_id,
    return_date,
    quantity,
    reason,
    *,
    cost=None,
    actor="",
    submission_token=None,
):
    quantity = _validated_stock_number(
        quantity, field_name="Supplier return quantity", allow_zero=False
    )
    reason = str(reason or "").strip()
    actor = str(actor or "").strip()[:120]
    if not reason or len(reason) > 500:
        raise ValueError("Enter a supplier return reason (500 characters or fewer).")
    try:
        day = date.fromisoformat(str(return_date or "").strip())
    except ValueError:
        raise ValueError("Choose a valid supplier return date.") from None
    if day.isoformat() != str(return_date or "").strip() or day > date.today():
        raise ValueError("Choose a valid supplier return date not in the future.")
    token = str(submission_token or uuid.uuid4().hex).strip()
    if not token or len(token) > 80:
        raise ValueError("Invalid return form token.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        item = conn.execute(
            """
            SELECT r.kind, p.id AS purchase_order_id, p.order_date,
                   p.status, p.location_id, i.*, product.actual_base,
                   product.generation AS current_generation
            FROM purchase_requests r
            JOIN purchase_orders p ON p.request_id = r.id
            JOIN purchase_order_items i ON i.purchase_order_id = p.id
            JOIN products product ON product.id = i.product_pk
            WHERE r.id = ? AND i.id = ?
            """,
            (request_id, purchase_order_item_id),
        ).fetchone()
        if item is None or item["kind"] != "direct":
            raise ValueError("Direct supplier request purchase line not found.")
        if item["status"] == "cancelled":
            raise ValueError("Cancelled purchase orders cannot accept returns.")
        if item["generation"] != item["current_generation"]:
            raise ValueError("The product generation has changed.")
        if day < date.fromisoformat(item["order_date"]):
            raise ValueError("Return date cannot be before the purchase order date.")
        if conn.execute(
            "SELECT 1 FROM supplier_settlements WHERE purchase_order_id = ?",
            (item["purchase_order_id"],),
        ).fetchone():
            raise ValueError("Use the existing supplier settlement to record this return.")
        prior_direct = conn.execute(
            """
            SELECT COALESCE(SUM(quantity), 0) AS quantity
            FROM purchase_request_returns WHERE purchase_order_item_id = ?
            """,
            (purchase_order_item_id,),
        ).fetchone()["quantity"]
        prior_settlement = conn.execute(
            """
            SELECT COALESCE(SUM(quantity), 0) AS quantity
            FROM supplier_returns
            WHERE purchase_order_id = ? AND product_pk = ?
              AND source_request_return_id IS NULL
            """,
            (item["purchase_order_id"], item["product_pk"]),
        ).fetchone()["quantity"]
        returnable = float(item["received_quantity"] or 0) - float(prior_direct or 0) - float(prior_settlement or 0)
        if quantity > returnable + 1e-9:
            raise ValueError(
                f"Return quantity cannot exceed the remaining received quantity ({max(returnable, 0):g})."
            )
        if cost is None or str(cost).strip() == "":
            cost = item["actual_base"]
        return_cost = _validated_stock_number(
            cost, field_name="Supplier return unit cost", allow_zero=False
        )
        product = conn.execute(
            """
            SELECT id, product_id, product_name, unit, generation, pool_id
            FROM products WHERE id = ?
            """,
            (item["product_pk"],),
        ).fetchone()
        base_product_pk = product["pool_id"] or product["id"]
        allocations = _expiry_batch_allocations(
            conn,
            base_product_pk,
            item["location_id"],
            quantity * _stock_unit_factor(conn, item["product_pk"]),
            purchase_order_id=item["purchase_order_id"],
        )
        conn.execute(
            """
            INSERT INTO purchase_request_returns
                (request_id, purchase_order_id, purchase_order_item_id,
                 return_date, quantity, cost, reason, product_pk,
                 product_generation, product_id, product_name, unit,
                 location_id, expiry_allocations_json, created_by,
                 submission_token)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                item["purchase_order_id"],
                purchase_order_item_id,
                day.isoformat(),
                quantity,
                return_cost,
                reason,
                product["id"],
                product["generation"],
                product["product_id"],
                product["product_name"],
                product["unit"] or "",
                item["location_id"],
                json.dumps(allocations),
                actor,
                token,
            ),
        )
        return_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        _record_stock_movement(
            conn,
            product,
            -quantity,
            "supplier_return",
            f"PRR-{return_id}",
            reason,
            actor,
            location_id=item["location_id"],
            batch_purchase_order_id=item["purchase_order_id"],
        )
        conn.commit()
        return return_id
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "submission_token" in str(exc):
            raise ValueError("This return form was already submitted.") from None
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_purchase_request_shipment(
    request_id,
    shipment_date,
    transport_method,
    transport_detail,
    note,
    items,
    *,
    actor="",
    submission_token=None,
):
    try:
        shipment_day = date.fromisoformat(str(shipment_date or "").strip())
    except ValueError:
        raise ValueError("Choose a valid shipment date.") from None
    if shipment_day.isoformat() != str(shipment_date or "").strip():
        raise ValueError("Choose a valid shipment date.")
    if shipment_day > date.today():
        raise ValueError("Shipment date cannot be in the future.")

    transport_method = str(transport_method or "").strip()
    if transport_method not in {"Rail", "Road", "Sea", "Air"}:
        raise ValueError("Choose a valid transport method.")
    transport_detail = str(transport_detail or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()[:120]
    if len(transport_detail) > 160 or len(note) > 500:
        raise ValueError("Shipment details are too long.")
    token = str(submission_token or uuid.uuid4().hex).strip()
    if not token or len(token) > 80:
        raise ValueError("Invalid shipment form token.")

    if not isinstance(items, list) or not items:
        raise ValueError("Enter at least one shipped quantity.")
    requested = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid shipment line.")
        try:
            line_id = int(item.get("line_id"))
        except (TypeError, ValueError):
            raise ValueError("Choose a valid purchase request line.") from None
        quantity = _validated_stock_number(
            item.get("quantity"),
            field_name="Shipped quantity",
            allow_zero=False,
        )
        requested[line_id] = requested.get(line_id, 0) + quantity

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        purchase_request = _purchase_request_snapshot(conn, request_id)
        if purchase_request is None or purchase_request["kind"] != "direct":
            raise ValueError("Direct purchase request not found.")
        if purchase_request["status"] not in {"open", "partial"}:
            raise ValueError("Only open direct requests can record shipments.")
        if shipment_day < date.fromisoformat(purchase_request["created_at"][:10]):
            raise ValueError("Shipment date cannot be before the request date.")
        lines_by_id = {line["id"]: line for line in purchase_request["items"]}
        normalized = []
        for line_id, quantity in requested.items():
            line = lines_by_id.get(line_id)
            if line is None:
                raise ValueError("Shipment line does not belong to this request.")
            remaining_to_ship = max(
                0,
                float(line["ordered_quantity"] or 0)
                - max(
                    float(line["received_quantity"] or 0),
                    float(line["shipped_quantity"] or 0),
                ),
            )
            if quantity > remaining_to_ship + 1e-9:
                raise ValueError(
                    f"Shipment quantity for {line['product_name']} exceeds "
                    "the ordered quantity not yet received or shipped."
                )
            normalized.append((line_id, quantity))
        cursor = conn.execute(
            """
            INSERT INTO purchase_request_shipments
                (request_id, shipment_date, transport_method,
                 transport_detail, note, created_by, submission_token)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                shipment_day.isoformat(),
                transport_method,
                transport_detail,
                note,
                actor,
                token,
            ),
        )
        shipment_id = cursor.lastrowid
        conn.executemany(
            """
            INSERT INTO purchase_request_shipment_lines
                (shipment_id, request_line_id, quantity)
            VALUES (?, ?, ?)
            """,
            [
                (shipment_id, line_id, quantity)
                for line_id, quantity in normalized
            ],
        )
        conn.commit()
        return shipment_id
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "submission_token" in str(exc):
            raise ValueError("This shipment form was already submitted.") from None
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cancel_purchase_request_line(
    request_id,
    line_id,
    quantity,
    reason,
    *,
    actor="",
    submission_token=None,
):
    quantity = _validated_stock_number(
        quantity, field_name="Cancelled quantity", allow_zero=False
    )
    reason = str(reason or "").strip()
    if not reason or len(reason) > 500:
        raise ValueError("Cancellation reason is required and must be 500 characters or fewer.")
    actor = str(actor or "").strip()[:120]
    token = str(submission_token or uuid.uuid4().hex).strip()
    if not token or len(token) > 80:
        raise ValueError("Invalid cancellation form token.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        purchase_request = _purchase_request_snapshot(conn, request_id)
        if purchase_request is None or purchase_request["kind"] != "direct":
            raise ValueError("Direct purchase request not found.")
        if purchase_request["status"] not in {"open", "partial"}:
            raise ValueError("Only open direct requests can cancel request lines.")
        line = next(
            (line for line in purchase_request["items"] if line["id"] == line_id),
            None,
        )
        if line is None:
            raise ValueError("Purchase request line not found.")
        if quantity > float(line["remaining_quantity"] or 0) + 1e-9:
            raise ValueError(
                "Only unreceived and unshipped request quantities can be cancelled."
            )
        cancellation_cursor = conn.execute(
            """
            INSERT INTO purchase_request_line_cancellations
                (request_id, request_line_id, quantity, reason, created_by,
                 submission_token)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (request_id, line_id, quantity, reason, actor, token),
        )
        unordered = min(quantity, float(line["available_to_order"] or 0))
        ordered_to_cancel = max(0.0, quantity - unordered)
        if ordered_to_cancel > 1e-9:
            order_lines = conn.execute(
                """
                SELECT i.id, i.ordered_quantity, i.cancelled_quantity,
                       i.received_quantity
                FROM purchase_order_items i
                JOIN purchase_orders p ON p.id = i.purchase_order_id
                WHERE i.request_line_id = ?
                  AND p.status IN ('open', 'partial')
                  AND p.checked_at IS NULL
                ORDER BY p.id DESC, i.id DESC
                """,
                (line_id,),
            ).fetchall()
            remaining_to_cancel = ordered_to_cancel
            for order_line in order_lines:
                reducible = max(
                    0.0,
                    float(order_line["ordered_quantity"])
                    - float(order_line["cancelled_quantity"] or 0)
                    - float(order_line["received_quantity"] or 0),
                )
                reduction = min(reducible, remaining_to_cancel)
                if reduction <= 1e-9:
                    continue
                conn.execute(
                    """
                    UPDATE purchase_order_items
                    SET cancelled_quantity = cancelled_quantity + ?
                    WHERE id = ?
                    """,
                    (reduction, order_line["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO purchase_order_line_cancellations
                        (cancellation_id, purchase_order_item_id, quantity)
                    VALUES (?, ?, ?)
                    """,
                    (cancellation_cursor.lastrowid, order_line["id"], reduction),
                )
                remaining_to_cancel -= reduction
                if remaining_to_cancel <= 1e-9:
                    break
            if remaining_to_cancel > 1e-9:
                raise ValueError(
                    "The linked purchase order quantities changed; only "
                    f"{ordered_to_cancel - remaining_to_cancel:g} ordered "
                    "quantity can be cancelled."
                )
            order_ids = [
                row["purchase_order_id"]
                for row in conn.execute(
                    """
                    SELECT DISTINCT i.purchase_order_id
                    FROM purchase_order_items i
                    WHERE i.request_line_id = ?
                    """,
                    (line_id,),
                ).fetchall()
            ]
            for purchase_order_id in order_ids:
                totals = conn.execute(
                    """
                    SELECT
                        SUM(i.ordered_quantity - i.cancelled_quantity) AS ordered,
                        SUM(i.received_quantity) AS received
                    FROM purchase_order_items i
                    WHERE i.purchase_order_id = ?
                    """,
                    (purchase_order_id,),
                ).fetchone()
                remaining_count = conn.execute(
                    """
                    SELECT COUNT(*) AS remaining
                    FROM purchase_order_items
                    WHERE purchase_order_id = ?
                      AND received_quantity < ordered_quantity - cancelled_quantity
                    """,
                    (purchase_order_id,),
                ).fetchone()["remaining"]
                next_status = (
                    "received" if remaining_count == 0 and totals["received"]
                    else "cancelled" if remaining_count == 0
                    else "partial" if totals["received"]
                    else "open"
                )
                conn.execute(
                    """
                    UPDATE purchase_orders
                    SET status = ?,
                        received_at = CASE WHEN ? = 'received'
                            THEN COALESCE(received_at, CURRENT_TIMESTAMP)
                            ELSE received_at END
                    WHERE id = ? AND status IN ('open', 'partial')
                    """,
                    (next_status, next_status, purchase_order_id),
                )
        conn.execute(
            """
            UPDATE purchase_request_lines
            SET cancelled_quantity = COALESCE(cancelled_quantity, 0) + ?
            WHERE id = ? AND request_id = ?
            """,
            (quantity, line_id, request_id),
        )
        _refresh_purchase_request_status(conn, request_id)
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "submission_token" in str(exc):
            raise ValueError("This cancellation form was already submitted.") from None
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_purchase_requests(*, kind=None, status=None):
    conditions = []
    params = []
    if kind in {"direct", "demand"}:
        conditions.append("kind = ?")
        params.append(kind)
    if status in {"open", "partial", "done", "closed", "cancelled", "merged"}:
        conditions.append("status = ?")
        params.append(status)
    where_sql = " WHERE " + " AND ".join(conditions) if conditions else ""
    conn = get_db_connection()
    try:
        request_ids = [
            row["id"]
            for row in conn.execute(
                f"SELECT id FROM purchase_requests{where_sql} ORDER BY id DESC",
                params,
            ).fetchall()
        ]
        return [
            _purchase_request_snapshot(conn, request_id)
            for request_id in request_ids
        ]
    finally:
        conn.close()


def create_purchase_request(
    supplier, kind, note, items, *, actor="", demand_day=None
):
    supplier = str(supplier or "").strip()
    kind = str(kind or "").strip().lower()
    note = str(note or "").strip()
    actor = str(actor or "").strip()[:120]
    if not supplier or len(supplier) > 200:
        raise ValueError("Supplier is required and must be 200 characters or fewer.")
    if kind not in {"demand", "direct"}:
        raise ValueError("Choose a valid purchase request type.")
    if len(note) > 500:
        raise ValueError("Request note must be 500 characters or fewer.")
    if not isinstance(items, list) or not items:
        raise ValueError("Add at least one product to the request.")
    if demand_day:
        try:
            if date.fromisoformat(str(demand_day)).isoformat() != str(demand_day):
                raise ValueError
        except ValueError:
            raise ValueError("Choose a valid demand date.") from None

    normalized = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid purchase request line.")
        raw_pk = item.get("product_pk")
        if isinstance(raw_pk, bool):
            raise ValueError("Choose a valid product.")
        try:
            product_pk = int(raw_pk)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid product.") from None
        if product_pk in seen:
            raise ValueError("Each product may appear only once in a request.")
        seen.add(product_pk)
        quantity = _validated_stock_number(
            item.get("quantity"),
            field_name="Requested quantity",
            allow_zero=False,
        )
        normalized.append((product_pk, quantity))

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        demand_rows = (
            {
                row["id"]: row
                for row in _demand_buy_list_rows(conn, demand_day)
            }
            if kind == "demand"
            else {}
        )
        product_rows = {}
        for product_pk, quantity in normalized:
            product = conn.execute(
                """
                SELECT id, product_id, product_name, unit, generation
                FROM products WHERE id = ?
                """,
                (product_pk,),
            ).fetchone()
            if product is None:
                raise ValueError(f"Product {product_pk} was not found.")
            if kind == "demand":
                current_need = float(
                    demand_rows.get(product_pk, {}).get("need", 0) or 0
                )
                if quantity > current_need + 1e-9:
                    raise ValueError(
                        f"Demand for {product['product_id']} changed; "
                        f"only {current_need:g} is currently needed."
                    )
            product_rows[product_pk] = product

        conn.execute(
            """
            INSERT INTO purchase_requests
                (request_code, supplier, kind, note, created_by)
            VALUES ('PENDING', ?, ?, ?, ?)
            """,
            (supplier, kind, note, actor),
        )
        request_id = conn.execute(
            "SELECT last_insert_rowid() AS id"
        ).fetchone()["id"]
        request_code = f"PR-{date.today():%Y%m%d}-{request_id:05d}"
        conn.execute(
            "UPDATE purchase_requests SET request_code = ? WHERE id = ?",
            (request_code, request_id),
        )
        conn.executemany(
            """
            INSERT INTO purchase_request_lines
                (request_id, product_pk, product_generation, product_id,
                 product_name, unit, quantity)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    request_id,
                    product_pk,
                    product_rows[product_pk]["generation"] or 1,
                    product_rows[product_pk]["product_id"],
                    product_rows[product_pk]["product_name"],
                    product_rows[product_pk]["unit"] or "",
                    quantity,
                )
                for product_pk, quantity in normalized
            ],
        )
        conn.commit()
        return request_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_purchase_request(request_id, supplier, note, quantities):
    supplier = str(supplier or "").strip()
    note = str(note or "").strip()
    if not supplier or len(supplier) > 200:
        raise ValueError("Supplier is required and must be 200 characters or fewer.")
    if len(note) > 500:
        raise ValueError("Request note must be 500 characters or fewer.")
    if not isinstance(quantities, dict):
        raise ValueError("Invalid purchase request quantities.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT * FROM purchase_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if request is None:
            raise ValueError("Purchase request not found.")
        if request["status"] not in {"open", "partial"}:
            raise ValueError("Only open purchase requests can be edited.")
        linked_order = conn.execute(
            """
            SELECT 1 FROM purchase_orders
            WHERE request_id = ? AND status != 'cancelled' LIMIT 1
            """,
            (request_id,),
        ).fetchone()
        if (
            supplier.casefold() != request["supplier"].strip().casefold()
            and linked_order
        ):
            raise ValueError("Cancel linked purchase orders before changing supplier.")
        lines = conn.execute(
            "SELECT * FROM purchase_request_lines WHERE request_id = ?",
            (request_id,),
        ).fetchall()
        expected_ids = {str(line["id"]) for line in lines}
        if set(map(str, quantities)) != expected_ids:
            raise ValueError("The submitted quantities do not match this request.")
        for line in lines:
            raw_value = quantities.get(line["id"], quantities.get(str(line["id"])))
            quantity = _validated_stock_number(
                raw_value,
                field_name="Requested quantity",
                allow_zero=False,
            )
            order_totals = conn.execute(
                """
                SELECT COALESCE(SUM(i.ordered_quantity - i.cancelled_quantity), 0) AS ordered,
                       COALESCE(SUM(i.received_quantity), 0) AS received
                FROM purchase_order_items i
                JOIN purchase_orders p ON p.id = i.purchase_order_id
                WHERE i.request_line_id = ? AND p.status != 'cancelled'
                """,
                (line["id"],),
            ).fetchone()
            shipped = conn.execute(
                """
                SELECT COALESCE(SUM(quantity), 0) AS quantity
                FROM purchase_request_shipment_lines
                WHERE request_line_id = ?
                """,
                (line["id"],),
            ).fetchone()["quantity"]
            minimum_quantity = max(
                float(order_totals["ordered"] or 0),
                float(order_totals["received"] or 0),
                float(shipped or 0),
            ) + float(line["cancelled_quantity"] or 0)
            if quantity + 1e-9 < minimum_quantity:
                raise ValueError(
                    f"{line['product_id']} cannot be reduced below its "
                    "quantity already ordered or cancelled."
                )
            if request["kind"] == "demand":
                current_need = {
                    row["id"]: float(row["need"] or 0)
                    for row in _demand_buy_list_rows(conn)
                }.get(line["product_pk"], 0.0)
                allowed = float(line["quantity"]) + current_need
                if quantity > allowed + 1e-9:
                    raise ValueError(
                        f"Demand for {line['product_id']} changed; "
                        f"no more than {allowed:g} can remain requested."
                    )
            conn.execute(
                "UPDATE purchase_request_lines SET quantity = ? WHERE id = ?",
                (quantity, line["id"]),
            )
        conn.execute(
            "UPDATE purchase_requests SET supplier = ?, note = ? WHERE id = ?",
            (supplier, note, request_id),
        )
        _refresh_purchase_request_status(conn, request_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_purchase_request_line(request_id, product_pk, quantity):
    quantity = _validated_stock_number(
        quantity, field_name="Requested quantity", allow_zero=False
    )
    if isinstance(product_pk, bool):
        raise ValueError("Choose a valid product.")
    try:
        product_pk = int(product_pk)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid product.") from None
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT * FROM purchase_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if request is None or request["status"] not in {"open", "partial"}:
            raise ValueError("This purchase request cannot be edited.")
        product = conn.execute(
            """
            SELECT id, product_id, product_name, unit, generation
            FROM products WHERE id = ?
            """,
            (product_pk,),
        ).fetchone()
        if product is None:
            raise ValueError("Choose a valid product.")
        if request["kind"] == "demand":
            current_need = next(
                (
                    float(row["need"] or 0)
                    for row in _demand_buy_list_rows(conn)
                    if row["id"] == product_pk
                ),
                0.0,
            )
            if quantity > current_need + 1e-9:
                raise ValueError(
                    f"Demand for {product['product_id']} changed; "
                    f"only {current_need:g} more can be requested."
                )
        existing = conn.execute(
            """
            SELECT * FROM purchase_request_lines
            WHERE request_id = ? AND product_pk = ?
            """,
            (request_id, product_pk),
        ).fetchone()
        if existing:
            next_quantity = float(existing["quantity"]) + quantity
            ordered = conn.execute(
                """
                SELECT COALESCE(SUM(i.ordered_quantity - i.cancelled_quantity), 0) AS quantity
                FROM purchase_order_items i
                JOIN purchase_orders p ON p.id = i.purchase_order_id
                WHERE i.request_line_id = ? AND p.status != 'cancelled'
                """,
                (existing["id"],),
            ).fetchone()["quantity"]
            if next_quantity + 1e-9 < float(ordered or 0):
                raise ValueError("The request line is already ordered.")
            conn.execute(
                "UPDATE purchase_request_lines SET quantity = ? WHERE id = ?",
                (next_quantity, existing["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO purchase_request_lines
                    (request_id, product_pk, product_generation, product_id,
                     product_name, unit, quantity)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    product_pk,
                    product["generation"] or 1,
                    product["product_id"],
                    product["product_name"],
                    product["unit"] or "",
                    quantity,
                ),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def remove_purchase_request_line(request_id, line_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT status FROM purchase_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if request is None or request["status"] not in {"open", "partial"}:
            raise ValueError("This purchase request cannot be edited.")
        line = conn.execute(
            """
            SELECT * FROM purchase_request_lines
            WHERE id = ? AND request_id = ?
            """,
            (line_id, request_id),
        ).fetchone()
        if line is None:
            raise ValueError("Purchase request line not found.")
        linked = conn.execute(
            """
            SELECT 1 FROM purchase_order_items i
            JOIN purchase_orders p ON p.id = i.purchase_order_id
            WHERE i.request_line_id = ? AND p.status != 'cancelled' LIMIT 1
            """,
            (line_id,),
        ).fetchone()
        if linked:
            raise ValueError("Cancel linked purchase orders before removing this line.")
        history = conn.execute(
            """
            SELECT 1 FROM purchase_request_shipments s
            JOIN purchase_request_shipment_lines si ON si.shipment_id = s.id
            WHERE si.request_line_id = ?
            UNION ALL
            SELECT 1 FROM purchase_request_line_cancellations
            WHERE request_line_id = ?
            LIMIT 1
            """,
            (line_id, line_id),
        ).fetchone()
        if history:
            raise ValueError("A line with shipment or cancellation history cannot be removed.")
        conn.execute("DELETE FROM purchase_request_lines WHERE id = ?", (line_id,))
        remaining = conn.execute(
            "SELECT 1 FROM purchase_request_lines WHERE request_id = ? LIMIT 1",
            (request_id,),
        ).fetchone()
        if not remaining:
            raise ValueError("A purchase request must keep at least one line.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def merge_purchase_requests(source_id, target_id):
    if source_id == target_id:
        raise ValueError("Choose a different request to merge into.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        source = conn.execute(
            "SELECT * FROM purchase_requests WHERE id = ?", (source_id,)
        ).fetchone()
        target = conn.execute(
            "SELECT * FROM purchase_requests WHERE id = ?", (target_id,)
        ).fetchone()
        if source is None or target is None:
            raise ValueError("Purchase request not found.")
        if source["status"] not in {"open", "partial"} or target["status"] not in {
            "open", "partial"
        }:
            raise ValueError("Only open purchase requests can be merged.")
        if (
            source["supplier"].strip().casefold()
            != target["supplier"].strip().casefold()
            or source["kind"] != target["kind"]
        ):
            raise ValueError(
                "Requests can only be merged when supplier and type match."
            )
        linked = conn.execute(
            """
            SELECT 1 FROM purchase_orders
            WHERE request_id IN (?, ?) AND status != 'cancelled' LIMIT 1
            """,
            (source_id, target_id),
        ).fetchone()
        if linked:
            raise ValueError("Cancel linked purchase orders before merging requests.")
        history = conn.execute(
            """
            SELECT 1 FROM purchase_request_shipments
            WHERE request_id IN (?, ?)
            UNION ALL
            SELECT 1 FROM purchase_request_line_cancellations
            WHERE request_id IN (?, ?)
            LIMIT 1
            """,
            (source_id, target_id, source_id, target_id),
        ).fetchone()
        if history:
            raise ValueError("Requests with shipment or line-cancellation history cannot be merged.")
        combined_note = target["note"] or ""
        if source["note"]:
            suffix = f"\nMerged from {source['request_code']}: {source['note']}"
            combined_note = f"{combined_note}{suffix}".strip()
        if len(combined_note) > 500:
            raise ValueError("Shorten request notes before merging.")
        for line in conn.execute(
            "SELECT * FROM purchase_request_lines WHERE request_id = ?",
            (source_id,),
        ).fetchall():
            target_line = conn.execute(
                """
                SELECT id FROM purchase_request_lines
                WHERE request_id = ? AND product_pk = ?
                """,
                (target_id, line["product_pk"]),
            ).fetchone()
            if target_line:
                conn.execute(
                    """
                    UPDATE purchase_request_lines SET quantity = quantity + ?
                    WHERE id = ?
                    """,
                    (line["quantity"], target_line["id"]),
                )
            else:
                conn.execute(
                    "UPDATE purchase_request_lines SET request_id = ? WHERE id = ?",
                    (target_id, line["id"]),
                )
        conn.execute(
            "UPDATE purchase_requests SET note = ? WHERE id = ?",
            (combined_note, target_id),
        )
        conn.execute(
            """
            UPDATE purchase_requests
            SET status = 'merged', merged_into_id = ?
            WHERE id = ?
            """,
            (target_id, source_id),
        )
        _refresh_purchase_request_status(conn, target_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cancel_purchase_request(request_id, reason, *, actor=""):
    reason = str(reason or "").strip()
    if not reason or len(reason) > 500:
        raise ValueError("Enter a cancellation reason (500 characters or fewer).")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT status FROM purchase_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if request is None or request["status"] not in {"open", "partial"}:
            raise ValueError("Only open purchase requests can be cancelled.")
        linked = conn.execute(
            """
            SELECT 1 FROM purchase_orders
            WHERE request_id = ? AND status != 'cancelled' LIMIT 1
            """,
            (request_id,),
        ).fetchone()
        if linked:
            raise ValueError(
                "Cancel linked purchase orders before cancelling this request."
            )
        conn.execute(
            """
            UPDATE purchase_requests
            SET status = 'cancelled', cancel_reason = ?, cancelled_by = ?
            WHERE id = ?
            """,
            (reason, str(actor or "").strip()[:120], request_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def close_purchase_request(request_id, *, actor=""):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT status FROM purchase_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if request is None or request["status"] not in {"open", "partial"}:
            raise ValueError("Only open purchase requests can be closed.")
        conn.execute(
            """
            UPDATE purchase_requests
            SET status = 'closed', closed_by = ?, closed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (str(actor or "").strip()[:120], request_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _refresh_purchase_request_status(conn, request_id):
    request = conn.execute(
        "SELECT status FROM purchase_requests WHERE id = ?", (request_id,)
    ).fetchone()
    if request is None or request["status"] not in {"open", "partial", "closed"}:
        return
    totals = conn.execute(
        """
        SELECT COALESCE(SUM(l.quantity), 0) AS requested,
               COALESCE(SUM(COALESCE(receipts.received, 0)), 0) AS received
        FROM purchase_request_lines l
        LEFT JOIN (
            SELECT i.request_line_id,
                   SUM(i.received_quantity) AS received
            FROM purchase_order_items i
            JOIN purchase_orders p ON p.id = i.purchase_order_id
            WHERE p.status != 'cancelled'
              AND i.request_line_id IS NOT NULL
            GROUP BY i.request_line_id
        ) receipts ON receipts.request_line_id = l.id
        WHERE l.request_id = ?
        """,
        (request_id,),
    ).fetchone()
    requested = float(totals["requested"] or 0)
    received = float(totals["received"] or 0)
    if request["status"] == "closed":
        if requested > 0 and received >= requested - 1e-9:
            conn.execute(
                "UPDATE purchase_requests SET status = 'done' WHERE id = ?",
                (request_id,),
            )
        return
    next_status = (
        "done" if requested > 0 and received >= requested - 1e-9
        else "partial" if received > 1e-9
        else "open"
    )
    conn.execute(
        "UPDATE purchase_requests SET status = ? WHERE id = ?",
        (next_status, request_id),
    )


def create_purchase_order_from_request(request_id, *, actor="", location_id=1):
    request = get_purchase_request(request_id)
    if request is None or request["status"] not in {"open", "partial"}:
        raise ValueError("This purchase request is no longer available for ordering.")
    lines = []
    for line in request["items"]:
        quantity = float(line["available_to_order"] or 0)
        if quantity <= 1e-9:
            continue
        if line["current_base_price"] is None:
            raise ValueError(
                f"{line['product_id']} is no longer available in the catalog."
            )
        lines.append(
            {
                "product_pk": line["product_pk"],
                "quantity": quantity,
                "unit_cost": line["current_base_price"],
                "request_line_id": line["id"],
            }
        )
    if not lines:
        raise ValueError("All request quantities are already on a purchase order.")
    return create_purchase_order(
        request["supplier"],
        lines,
        note=f"Created from {request['request_code']}",
        actor=actor,
        request_id=request_id,
        location_id=location_id,
    )


def link_purchase_order_to_request(request_id, purchase_order_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT * FROM purchase_requests WHERE id = ?", (request_id,)
        ).fetchone()
        order = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ?", (purchase_order_id,)
        ).fetchone()
        if request is None or request["status"] not in {"open", "partial"}:
            raise ValueError("This purchase request is no longer available.")
        if order is None or order["status"] == "cancelled":
            raise ValueError("Choose an active purchase order.")
        if order["request_id"] not in (None, request_id):
            raise ValueError("This purchase order is already linked to another request.")
        if (
            request["supplier"].strip().casefold()
            != order["supplier"].strip().casefold()
        ):
            raise ValueError("The purchase order supplier does not match the request.")
        order_lines = conn.execute(
            """
            SELECT * FROM purchase_order_items
            WHERE purchase_order_id = ? ORDER BY id
            """,
            (purchase_order_id,),
        ).fetchall()
        if not order_lines:
            raise ValueError("This purchase order has no lines to link.")
        links = []
        for order_line in order_lines:
            request_line = conn.execute(
                """
                SELECT * FROM purchase_request_lines
                WHERE request_id = ? AND product_pk = ?
                """,
                (request_id, order_line["product_pk"]),
            ).fetchone()
            if (
                request_line is None
                or request_line["product_generation"] != order_line["generation"]
            ):
                raise ValueError(
                    f"{order_line['product_id']} is not a matching request line."
                )
            if order_line["request_line_id"] not in (None, request_line["id"]):
                raise ValueError("A purchase order line is already linked elsewhere.")
            ordered = conn.execute(
                """
                SELECT COALESCE(SUM(i.ordered_quantity - i.cancelled_quantity), 0) AS quantity
                FROM purchase_order_items i
                JOIN purchase_orders p ON p.id = i.purchase_order_id
                WHERE i.request_line_id = ? AND p.status != 'cancelled'
                  AND i.purchase_order_id != ?
                """,
                (request_line["id"], purchase_order_id),
            ).fetchone()["quantity"]
            available = max(
                0.0, float(request_line["quantity"]) - float(ordered or 0)
            )
            if float(order_line["ordered_quantity"]) > available + 1e-9:
                raise ValueError(
                    f"{order_line['product_id']} exceeds the remaining request quantity."
                )
            links.append((request_line["id"], order_line["id"]))
        conn.execute(
            "UPDATE purchase_orders SET request_id = ? WHERE id = ?",
            (request_id, purchase_order_id),
        )
        conn.executemany(
            "UPDATE purchase_order_items SET request_line_id = ? WHERE id = ?",
            links,
        )
        _refresh_purchase_request_status(conn, request_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _purchase_costing_values(extra_cost, extra_note, fx_currency, fx_amount, fx_rate):
    extra_cost = _validated_stock_number(
        extra_cost, field_name="Extra cost", allow_zero=True
    )
    extra_note = str(extra_note or "").strip()
    fx_currency = str(fx_currency or "").strip().upper()
    if len(extra_note) > 500:
        raise ValueError("Purchase order details are too long.")
    if fx_currency:
        if fx_currency not in {"USD", "THB", "RMB", "INR"}:
            raise ValueError("Choose a supported foreign currency.")
        if fx_rate is None or str(fx_rate).strip() == "":
            raise ValueError("A positive exchange rate is required for the currency memo.")
        fx_rate = _validated_stock_number(
            fx_rate, field_name="Exchange rate", allow_zero=False
        )
        fx_amount = (
            None
            if fx_amount is None or str(fx_amount).strip() == ""
            else _validated_stock_number(
                fx_amount, field_name="Foreign amount", allow_zero=True
            )
        )
    elif any(value is not None and str(value).strip() for value in (fx_amount, fx_rate)):
        raise ValueError("Choose a currency before entering an amount or rate.")
    else:
        fx_amount = None
        fx_rate = None
    return extra_cost, extra_note, fx_currency or None, fx_amount, fx_rate


def create_purchase_order(
    supplier,
    items,
    *,
    order_date=None,
    invoice_number="",
    note="",
    actor="",
    extra_cost: str | int | float = 0,
    extra_note="",
    fx_currency="",
    fx_amount=None,
    fx_rate=None,
    request_id=None,
    location_id=1,
):
    supplier = str(supplier or "").strip()
    invoice_number = str(invoice_number or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    extra_cost, extra_note, fx_currency, fx_amount, fx_rate = (
        _purchase_costing_values(
            extra_cost, extra_note, fx_currency, fx_amount, fx_rate
        )
    )
    order_date = str(order_date or date.today().isoformat()).strip()
    if not supplier or len(supplier) > 200:
        raise ValueError("Supplier is required and must be 200 characters or fewer.")
    if (
        len(invoice_number) > 120
        or len(note) > 500
        or len(actor) > 120
    ):
        raise ValueError("Purchase order details are too long.")
    try:
        if date.fromisoformat(order_date).isoformat() != order_date:
            raise ValueError
    except ValueError:
        raise ValueError("Choose a valid purchase date.") from None
    if not isinstance(items, list) or not items:
        raise ValueError("Add at least one product to the purchase order.")
    if request_id is not None:
        if isinstance(request_id, bool):
            raise ValueError("Choose a valid purchase request.")
        try:
            request_id = int(request_id)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid purchase request.") from None

    normalized_items = []
    seen_products = set()
    seen_request_lines = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid purchase order line.")
        raw_pk = item.get("product_pk")
        if isinstance(raw_pk, bool):
            raise ValueError("Choose a valid product.")
        try:
            product_pk = int(raw_pk)
        except (TypeError, ValueError):
            raise ValueError("Choose a valid product.") from None
        if product_pk in seen_products:
            raise ValueError("Each product may appear only once on a purchase order.")
        seen_products.add(product_pk)
        quantity = _validated_stock_number(
            item.get("quantity"), field_name="Ordered quantity", allow_zero=False
        )
        unit_cost = _validated_stock_number(
            item.get("unit_cost", 0), field_name="Unit cost", allow_zero=True
        )
        raw_request_line_id = item.get("request_line_id")
        if raw_request_line_id in (None, ""):
            request_line_id = None
        else:
            if isinstance(raw_request_line_id, bool):
                raise ValueError("Choose a valid purchase request line.")
            try:
                request_line_id = int(raw_request_line_id)
            except (TypeError, ValueError):
                raise ValueError("Choose a valid purchase request line.") from None
            if request_line_id in seen_request_lines:
                raise ValueError("Each request line may appear only once.")
            seen_request_lines.add(request_line_id)
        if request_id is None and request_line_id is not None:
            raise ValueError("A request line requires its purchase request.")
        if request_id is not None and request_line_id is None:
            raise ValueError("Every linked purchase line must come from the request.")
        normalized_items.append(
            (product_pk, quantity, unit_cost, request_line_id)
        )

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        location_id = _validated_stock_location_id(conn, location_id)
        source_request = None
        if request_id is not None:
            source_request = conn.execute(
                "SELECT * FROM purchase_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
            if (
                source_request is None
                or source_request["status"] not in {"open", "partial"}
                or source_request["supplier"].strip().casefold()
                != supplier.casefold()
            ):
                raise ValueError(
                    "This purchase request is no longer available for ordering."
                )
        product_rows = {}
        for product_pk, *_ in normalized_items:
            product = conn.execute(
                """
                SELECT id, product_id, product_name, unit, generation
                FROM products WHERE id = ?
                """,
                (product_pk,),
            ).fetchone()
            if product is None:
                raise ValueError(f"Product {product_pk} was not found.")
            product_rows[product_pk] = product
        if request_id is not None:
            for product_pk, quantity, _, request_line_id in normalized_items:
                request_line = conn.execute(
                    """
                    SELECT * FROM purchase_request_lines
                    WHERE id = ? AND request_id = ?
                    """,
                    (request_line_id, request_id),
                ).fetchone()
                if (
                    request_line is None
                    or request_line["product_pk"] != product_pk
                    or request_line["product_generation"]
                    != product_rows[product_pk]["generation"]
                ):
                    raise ValueError("A purchase request line has changed.")
                already_ordered = conn.execute(
                    """
                    SELECT COALESCE(SUM(i.ordered_quantity - i.cancelled_quantity), 0) AS quantity
                    FROM purchase_order_items i
                    JOIN purchase_orders p ON p.id = i.purchase_order_id
                    WHERE i.request_line_id = ? AND p.status != 'cancelled'
                    """,
                    (request_line_id,),
                ).fetchone()["quantity"]
                available = max(
                    0.0, float(request_line["quantity"]) - float(already_ordered)
                )
                if quantity > available + 1e-9:
                    raise ValueError(
                        f"Requested quantity for {request_line['product_id']} "
                        f"has changed; {available:g} remains to order."
                    )

        conn.execute(
            """
            INSERT INTO purchase_orders
                (order_code, supplier, invoice_number, order_date, note,
                 created_by, extra_cost, extra_note, fx_currency, fx_amount, fx_rate,
                 request_id, location_id)
            VALUES ('PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                supplier, invoice_number, order_date, note, actor, extra_cost,
                extra_note, fx_currency or None, fx_amount, fx_rate, request_id,
                location_id,
            ),
        )
        purchase_order_id = conn.execute(
            "SELECT last_insert_rowid() AS id"
        ).fetchone()["id"]
        order_code = f"PO-{date.today():%Y%m%d}-{purchase_order_id:05d}"
        conn.execute(
            "UPDATE purchase_orders SET order_code = ? WHERE id = ?",
            (order_code, purchase_order_id),
        )
        conn.executemany(
            """
            INSERT INTO purchase_order_items
                (purchase_order_id, product_pk, product_id, product_name, unit,
                 generation, ordered_quantity, unit_cost, request_line_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    purchase_order_id,
                    product_pk,
                    product_rows[product_pk]["product_id"],
                    product_rows[product_pk]["product_name"],
                    product_rows[product_pk]["unit"] or "",
                    product_rows[product_pk]["generation"] or 1,
                    quantity,
                    unit_cost,
                    request_line_id,
                )
                for product_pk, quantity, unit_cost, request_line_id
                in normalized_items
            ],
        )
        conn.commit()
        return purchase_order_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_purchase_order_costing(
    purchase_order_id,
    *,
    extra_cost,
    extra_note="",
    fx_currency="",
    fx_amount=None,
    fx_rate=None,
):
    values = _purchase_costing_values(
        extra_cost, extra_note, fx_currency, fx_amount, fx_rate
    )
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT status, checked_at FROM purchase_orders WHERE id = ?",
            (purchase_order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("Purchase order not found.")
        if order["status"] == "cancelled" or order["checked_at"]:
            raise ValueError("Costs cannot be changed after cancellation or finance check.")
        conn.execute(
            """
            UPDATE purchase_orders
            SET extra_cost = ?, extra_note = ?, fx_currency = ?,
                fx_amount = ?, fx_rate = ?
            WHERE id = ?
            """,
            (*values, purchase_order_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_purchase_orders():
    conn = get_db_connection()
    rows = conn.execute("""
        SELECT p.*, locations.name AS location_name,
               COUNT(i.id) AS line_count,
               COALESCE(SUM(
                   (i.ordered_quantity - i.cancelled_quantity) * i.unit_cost
               ), 0) AS total_cost,
               COALESCE(SUM(i.received_quantity), 0) AS received_quantity,
               COALESCE(SUM(i.ordered_quantity - i.cancelled_quantity), 0) AS ordered_quantity
        FROM purchase_orders p
        LEFT JOIN stock_locations locations ON locations.id = p.location_id
        LEFT JOIN purchase_order_items i ON i.purchase_order_id = p.id
        GROUP BY p.id
        ORDER BY p.id DESC
    """).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_purchase_order(purchase_order_id):
    conn = get_db_connection()
    order = conn.execute(
        """
        SELECT p.*, locations.name AS location_name
        FROM purchase_orders p
        LEFT JOIN stock_locations locations ON locations.id = p.location_id
        WHERE p.id = ?
        """,
        (purchase_order_id,),
    ).fetchone()
    if order is None:
        conn.close()
        return None, []
    items = conn.execute("""
        SELECT i.*, p.base_price AS current_base_price,
               MAX(
                   0,
                   i.ordered_quantity - i.cancelled_quantity
                   - i.received_quantity
               ) AS remaining_quantity,
               COALESCE(p.risk_pct, 0) AS risk_pct
        FROM purchase_order_items i
        LEFT JOIN products p ON p.id = i.product_pk
        WHERE i.purchase_order_id = ?
        ORDER BY i.product_id
    """, (purchase_order_id,)).fetchall()
    conn.close()
    return dict(order), [dict(item) for item in items]


def get_purchase_order_prepayments(purchase_order_id):
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, payment_date, amount_ks, method, reference, note,
                   foreign_amount, currency, fx_rate, paid_by, created_at,
                   settlement_payment_id
            FROM purchase_order_prepayments
            WHERE purchase_order_id = ?
            ORDER BY payment_date, id
            """,
            (purchase_order_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def record_purchase_order_prepayment(
    purchase_order_id,
    payment_date,
    amount_ks,
    method,
    reference="",
    *,
    foreign_amount=None,
    currency="",
    fx_rate=None,
    note="",
    actor="",
    submission_token=None,
):
    amount_ks = _validated_stock_number(
        amount_ks, field_name="Payment amount (Ks)", allow_zero=False
    )
    try:
        payment_day = date.fromisoformat(str(payment_date or "").strip())
    except ValueError:
        raise ValueError("Choose a valid payment date.") from None
    if payment_day.isoformat() != str(payment_date or "").strip():
        raise ValueError("Choose a valid payment date.")
    if payment_day > date.today():
        raise ValueError("Payment date cannot be in the future.")
    method = str(method or "").strip()
    if method not in {"cash", "bank_transfer", "other"}:
        raise ValueError("Choose a valid supplier payment method.")
    reference = str(reference or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    currency = str(currency or "").strip().upper()
    if len(reference) > 120 or len(note) > 500 or len(actor) > 120:
        raise ValueError("Supplier payment details are too long.")
    foreign_amount_value = None
    if str(foreign_amount or "").strip():
        foreign_amount_value = _validated_stock_number(
            foreign_amount,
            field_name="Foreign payment amount",
            allow_zero=False,
        )
    fx_rate_value = None
    if str(fx_rate or "").strip():
        fx_rate_value = _validated_stock_number(
            fx_rate, field_name="Exchange rate", allow_zero=False
        )
    if (
        foreign_amount_value is not None
        or fx_rate_value is not None
        or currency
    ) and (
        foreign_amount_value is None
        or fx_rate_value is None
        or not currency
        or len(currency) > 10
    ):
        raise ValueError(
            "Enter a currency, foreign amount, and exchange rate together."
        )
    token = str(submission_token or uuid.uuid4().hex).strip()
    if not token or len(token) > 80:
        raise ValueError("Invalid payment form token.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        purchase = conn.execute(
            """
            SELECT p.status, p.order_date, p.checked_at, p.request_id,
                   r.kind AS request_kind
            FROM purchase_orders p
            LEFT JOIN purchase_requests r ON r.id = p.request_id
            WHERE p.id = ?
            """,
            (purchase_order_id,),
        ).fetchone()
        if purchase is None:
            raise ValueError("Purchase order not found.")
        if purchase["request_kind"] != "direct":
            raise ValueError(
                "Prepayments are available only for direct supplier requests."
            )
        if purchase["status"] not in {"open", "partial", "received"}:
            raise ValueError("This purchase order cannot accept a prepayment.")
        if purchase["status"] == "received" and not purchase["checked_at"]:
            raise ValueError(
                "Complete the finance check before paying for fully received goods."
            )
        if payment_day < date.fromisoformat(purchase["order_date"]):
            raise ValueError("Payment date cannot be before the purchase order date.")
        existing_settlement = conn.execute(
            """
            SELECT id FROM supplier_settlements WHERE purchase_order_id = ?
            """,
            (purchase_order_id,),
        ).fetchone()
        if existing_settlement:
            raise ValueError(
                "A settlement exists for this purchase order; record payment there."
            )
        conn.execute(
            """
            INSERT INTO purchase_order_prepayments
                (purchase_order_id, payment_date, amount_ks, method, reference,
                 note, foreign_amount, currency, fx_rate, paid_by,
                 submission_token)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                purchase_order_id,
                payment_day.isoformat(),
                amount_ks,
                method,
                reference,
                note,
                foreign_amount_value,
                currency,
                fx_rate_value,
                actor,
                token,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "submission_token" in str(exc):
            raise ValueError("This payment form was already submitted.") from None
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _transfer_purchase_order_prepayments(conn, purchase_order_id, settlement_id):
    rows = conn.execute(
        """
        SELECT * FROM purchase_order_prepayments
        WHERE purchase_order_id = ? AND settlement_payment_id IS NULL
        ORDER BY payment_date, id
        """,
        (purchase_order_id,),
    ).fetchall()
    for row in rows:
        cursor = conn.execute(
            """
            INSERT INTO supplier_settlement_payments
                (settlement_id, payment_date, amount_ks, method, reference,
                 note, foreign_amount, currency, fx_rate, paid_by,
                 submission_token, source_prepayment_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                settlement_id,
                row["payment_date"],
                row["amount_ks"],
                row["method"],
                row["reference"],
                row["note"],
                row["foreign_amount"],
                row["currency"],
                row["fx_rate"],
                row["paid_by"],
                f"po-prepayment:{row['id']}",
                row["id"],
            ),
        )
        conn.execute(
            """
            UPDATE purchase_order_prepayments
            SET settlement_payment_id = ? WHERE id = ?
            """,
            (cursor.lastrowid, row["id"]),
        )


def _transfer_purchase_request_finance(conn, purchase_order_id, settlement_id):
    adjustments = conn.execute(
        """
        SELECT a.* FROM purchase_request_adjustments a
        LEFT JOIN supplier_settlement_adjustments sa
          ON sa.source_request_adjustment_id = a.id
        WHERE a.purchase_order_id = ? AND sa.id IS NULL
        ORDER BY a.adjustment_date, a.id
        """,
        (purchase_order_id,),
    ).fetchall()
    for row in adjustments:
        conn.execute(
            """
            INSERT INTO supplier_settlement_adjustments
                (settlement_id, adjustment_date, amount, reason, created_by,
                 submission_token, source_request_adjustment_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                settlement_id,
                row["adjustment_date"],
                row["amount"],
                row["reason"],
                row["created_by"],
                f"request-adjustment:{row['id']}",
                row["id"],
            ),
        )
        conn.execute(
            """
            UPDATE supplier_settlements
            SET adjust = COALESCE(adjust, 0) + ?,
                adjust_note = CASE WHEN COALESCE(adjust_note, '') = ''
                    THEN ? ELSE adjust_note || '; ' || ? END
            WHERE id = ?
            """,
            (row["amount"], row["reason"], row["reason"], settlement_id),
        )

    returns = conn.execute(
        """
        SELECT r.* FROM purchase_request_returns r
        WHERE r.purchase_order_id = ? AND r.settlement_return_id IS NULL
        ORDER BY r.return_date, r.id
        """,
        (purchase_order_id,),
    ).fetchall()
    for row in returns:
        cursor = conn.execute(
            """
            INSERT INTO supplier_returns
                (return_code, settlement_id, purchase_order_id, product_pk,
                 product_generation, product_id, product_name, unit,
                 location_id, quantity, cost, reason, created_by,
                 expiry_allocations_json, source_request_return_id)
            VALUES ('', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                settlement_id,
                purchase_order_id,
                row["product_pk"],
                row["product_generation"],
                row["product_id"],
                row["product_name"],
                row["unit"],
                row["location_id"],
                row["quantity"],
                row["cost"],
                row["reason"],
                row["created_by"],
                row["expiry_allocations_json"],
                row["id"],
            ),
        )
        return_id = cursor.lastrowid
        conn.execute(
            "UPDATE supplier_returns SET return_code = ? WHERE id = ?",
            (f"SRT-{return_id:05d}", return_id),
        )
        conn.execute(
            """
            UPDATE purchase_request_returns
            SET settlement_return_id = ? WHERE id = ?
            """,
            (return_id, row["id"]),
        )


def review_purchase_order(purchase_order_id, base_prices, *, actor=""):
    actor = str(actor or "").strip()[:120]
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT status, checked_at FROM purchase_orders WHERE id = ?",
            (purchase_order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("Purchase order not found.")
        if order["status"] != "received":
            raise ValueError("Only fully received purchase orders can be reviewed.")
        if order["checked_at"]:
            raise ValueError("This purchase order has already been reviewed.")

        lines = conn.execute(
            "SELECT * FROM purchase_order_items WHERE purchase_order_id = ?",
            (purchase_order_id,),
        ).fetchall()
        valid_line_ids = {line["id"] for line in lines}
        if set(base_prices) != valid_line_ids:
            raise ValueError("The submitted review does not match this purchase order.")

        for line in lines:
            if line["received_quantity"] <= 0:
                continue
            raw_value = base_prices[line["id"]]
            if raw_value is None or str(raw_value).strip() == "":
                continue
            base_price = _validated_stock_number(
                raw_value, field_name="Base Price", allow_zero=True
            )
            product = conn.execute(
                """
                SELECT id, product_id, product_name, generation,
                       retail, wholesale, base_price, actual_base, b2c
                FROM products WHERE id = ?
                """,
                (line["product_pk"],),
            ).fetchone()
            if product is None or product["generation"] != line["generation"]:
                raise ValueError(
                    f"{line['product_id']} changed or was removed before review."
                )
            if product["base_price"] == base_price:
                continue
            _log_price_change(
                conn,
                product_id=product["product_id"],
                product_name=product["product_name"],
                old_retail=product["retail"],
                new_retail=product["retail"],
                old_wholesale=product["wholesale"],
                new_wholesale=product["wholesale"],
                source="purchase_check",
                generation=product["generation"] or 1,
                old_base_price=product["base_price"],
                new_base_price=base_price,
                old_actual_base=product["actual_base"],
                new_actual_base=product["actual_base"],
                old_b2c=product["b2c"],
                new_b2c=product["b2c"],
            )
            conn.execute(
                "UPDATE products SET base_price = ? WHERE id = ?",
                (base_price, product["id"]),
            )

        conn.execute(
            """
            UPDATE purchase_orders
            SET checked_by = ?, checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (actor, purchase_order_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def receive_purchase_order(
    purchase_order_id, quantities, *, actor="", expiry_dates=None
):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ?",
            (purchase_order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("Purchase order not found.")
        if order["status"] not in {"open", "partial"}:
            raise ValueError("This purchase order cannot receive more stock.")
        lines = conn.execute(
            "SELECT * FROM purchase_order_items WHERE purchase_order_id = ?",
            (purchase_order_id,),
        ).fetchall()
        valid_line_ids = {line["id"] for line in lines}
        if set(quantities) != valid_line_ids:
            raise ValueError("The submitted receipt does not match this purchase order.")
        expiry_dates = expiry_dates or {}
        if set(expiry_dates) - valid_line_ids:
            raise ValueError("An expiry date was submitted for an unknown purchase line.")

        receipt_values = {}
        expiry_values = {}
        received_any = False
        for line in lines:
            raw_value = quantities[line["id"]]
            quantity = (
                0.0
                if raw_value is None or str(raw_value).strip() == ""
                else _validated_stock_number(
                    raw_value, field_name="Received quantity", allow_zero=True
                )
            )
            remaining = (
                line["ordered_quantity"]
                - line["cancelled_quantity"]
                - line["received_quantity"]
            )
            if quantity > remaining + 1e-9:
                raise ValueError(
                    f"Cannot receive more than the remaining {remaining:g} "
                    f"{line['unit']} for {line['product_id']}."
                )
            receipt_values[line["id"]] = quantity
            raw_expiry = expiry_dates.get(line["id"], "")
            if raw_expiry is None or str(raw_expiry).strip() == "":
                expiry_values[line["id"]] = None
            else:
                try:
                    parsed_expiry = date.fromisoformat(str(raw_expiry).strip())
                except ValueError:
                    raise ValueError("Expiry dates must use YYYY-MM-DD format.") from None
                if parsed_expiry.isoformat() != str(raw_expiry).strip():
                    raise ValueError("Expiry dates must use YYYY-MM-DD format.")
                expiry_values[line["id"]] = parsed_expiry.isoformat()
            received_any = received_any or quantity > 0
        if not received_any:
            raise ValueError("Enter a received quantity for at least one product.")

        for line in lines:
            quantity = receipt_values[line["id"]]
            if quantity <= 0:
                continue
            product = conn.execute(
                """
                SELECT id, product_id, product_name, unit, generation
                FROM products WHERE id = ?
                """,
                (line["product_pk"],),
            ).fetchone()
            if product is None or product["generation"] != line["generation"]:
                raise ValueError(
                    f"{line['product_id']} changed or was removed before receiving."
                )
            _record_stock_movement(
                conn,
                product,
                quantity,
                "purchase_receipt",
                order["order_code"],
                order["invoice_number"],
                str(actor or "").strip()[:120],
                location_id=order["location_id"],
            )
            conn.execute(
                """
                UPDATE purchase_order_items
                SET received_quantity = received_quantity + ?
                WHERE id = ?
                """,
                (quantity, line["id"]),
            )
            conn.execute(
                """
                INSERT INTO purchase_receipt_batches
                    (purchase_order_item_id, purchase_order_id, product_pk,
                     product_id, product_name, quantity, expiry_date, received_by,
                     stock_location_id, stock_pack_factor)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    line["id"], purchase_order_id, line["product_pk"],
                    product["product_id"], product["product_name"], quantity,
                    expiry_values[line["id"]], str(actor or "").strip()[:120],
                    order["location_id"], _stock_unit_factor(conn, product["id"]),
                ),
            )
            batch_id = conn.execute(
                "SELECT last_insert_rowid() AS id"
            ).fetchone()["id"]
            conn.execute(
                """
                INSERT INTO stock_batch_balances
                    (batch_id, location_id, remaining_base_quantity)
                VALUES (?, ?, ?)
                """,
                (
                    batch_id,
                    order["location_id"],
                    quantity * _stock_unit_factor(conn, product["id"]),
                ),
            )

        remaining_count = conn.execute(
            """
            SELECT COUNT(*) AS remaining
            FROM purchase_order_items
            WHERE purchase_order_id = ?
              AND received_quantity < ordered_quantity - cancelled_quantity
            """,
            (purchase_order_id,),
        ).fetchone()["remaining"]
        any_received = conn.execute(
            """
            SELECT 1 FROM purchase_order_items
            WHERE purchase_order_id = ? AND received_quantity > 0 LIMIT 1
            """,
            (purchase_order_id,),
        ).fetchone()
        next_status = "received" if remaining_count == 0 else (
            "partial" if any_received else "open"
        )
        conn.execute(
            """
            UPDATE purchase_orders
            SET status = ?,
                received_at = CASE WHEN ? = 'received'
                    THEN CURRENT_TIMESTAMP ELSE received_at END
            WHERE id = ?
            """,
            (next_status, next_status, purchase_order_id),
        )
        if order["request_id"] is not None:
            _refresh_purchase_request_status(conn, order["request_id"])
        conn.commit()
        return next_status
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_expiring_purchase_batches(*, through_date=None):
    through_date = through_date or (date.today() + timedelta(days=60)).isoformat()
    try:
        parsed_date = date.fromisoformat(str(through_date))
    except (TypeError, ValueError):
        raise ValueError("Expiry cutoff must use YYYY-MM-DD format.") from None
    if parsed_date.isoformat() != str(through_date):
        raise ValueError("Expiry cutoff must use YYYY-MM-DD format.")
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT b.*, b.quantity AS received_quantity,
                   p.order_code, p.supplier, p.invoice_number,
                   i.unit, i.received_quantity AS line_received_quantity,
                   balances.location_id, l.name AS location_name,
                   balances.remaining_base_quantity /
                       COALESCE(b.stock_pack_factor, 1) AS remaining_quantity
            FROM purchase_receipt_batches b
            JOIN purchase_orders p ON p.id = b.purchase_order_id
            JOIN purchase_order_items i ON i.id = b.purchase_order_item_id
            JOIN (
                SELECT batch_id, location_id,
                       SUM(remaining_base_quantity) AS remaining_base_quantity
                FROM (
                    SELECT batch_id, location_id, remaining_base_quantity
                    FROM stock_batch_balances
                    UNION ALL
                    SELECT batch_id, location_id, remaining_base_quantity
                    FROM stock_display_batch_balances
                )
                GROUP BY batch_id, location_id
            ) balances ON balances.batch_id = b.id
            JOIN stock_locations l ON l.id = balances.location_id
            WHERE b.expiry_date IS NOT NULL
              AND b.expiry_date <= ?
              AND p.status != 'cancelled'
              AND balances.remaining_base_quantity > 1e-9
            ORDER BY b.expiry_date, b.product_name COLLATE NOCASE, b.id, l.name
            """,
            (parsed_date.isoformat(),),
        ).fetchall()
        today = date.today()
        result = []
        for row in rows:
            batch = dict(row)
            batch["quantity"] = batch.pop("remaining_quantity")
            batch["days_left"] = (
                date.fromisoformat(batch["expiry_date"]) - today
            ).days
            result.append(batch)
        return result
    finally:
        conn.close()


def cancel_purchase_order(purchase_order_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT status FROM purchase_orders WHERE id = ?",
            (purchase_order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("Purchase order not found.")
        if order["status"] not in {"open", "partial"}:
            raise ValueError("This purchase order cannot be cancelled.")
        received = conn.execute(
            """
            SELECT 1 FROM purchase_order_items
            WHERE purchase_order_id = ? AND received_quantity > 0 LIMIT 1
            """,
            (purchase_order_id,),
        ).fetchone()
        if received:
            raise ValueError(
                "A purchase order with received stock cannot be cancelled; "
                "record a supplier return instead."
            )
        conn.execute(
            "UPDATE purchase_orders SET status = 'cancelled' WHERE id = ?",
            (purchase_order_id,),
        )
        linked_request = conn.execute(
            "SELECT request_id FROM purchase_orders WHERE id = ?",
            (purchase_order_id,),
        ).fetchone()
        if linked_request and linked_request["request_id"] is not None:
            _refresh_purchase_request_status(conn, linked_request["request_id"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _supplier_settlement_return_rows(conn, settlement_id):
    rows = conn.execute(
        """
        SELECT * FROM supplier_returns
        WHERE settlement_id = ?
        ORDER BY id
        """,
        (settlement_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _supplier_settlement_live_figures(conn, settlement):
    items = conn.execute(
        """
        SELECT i.product_pk, i.product_id, i.product_name, i.unit,
               i.generation, i.received_quantity, i.unit_cost,
               p.actual_base
        FROM purchase_order_items i
        LEFT JOIN products p ON p.id = i.product_pk
        WHERE i.purchase_order_id = ?
        ORDER BY i.product_id
        """,
        (settlement["purchase_order_id"],),
    ).fetchall()

    lines = []
    missing = []
    gross = 0.0
    bill = 0.0
    for item in items:
        quantity = float(item["received_quantity"] or 0)
        unit_cost = float(item["unit_cost"] or 0)
        actual_base = item["actual_base"]
        actual_total = (
            quantity * float(actual_base)
            if actual_base is not None and float(actual_base) > 0
            else None
        )
        bill_total = quantity * unit_cost
        if actual_total is None:
            missing.append(item["product_name"])
        else:
            gross += actual_total
        bill += bill_total
        lines.append({
            "product_pk": item["product_pk"],
            "product_id": item["product_id"],
            "product_name": item["product_name"],
            "unit": item["unit"],
            "quantity": quantity,
            "unit_cost": unit_cost,
            "actual_base": actual_base,
            "bill_total": bill_total,
            "actual_total": actual_total,
        })

    returns = _supplier_settlement_return_rows(conn, settlement["id"])
    return_value = sum(
        float(row["quantity"]) * float(row["cost"])
        for row in returns
    )
    adjustment = float(settlement["adjust"] or 0)
    return {
        "lines": lines,
        "missing": missing,
        "gross": gross,
        "bill": bill,
        "returns": returns,
        "return_value": return_value,
        "adjustment": adjustment,
        "payable": gross - return_value + adjustment,
    }


def _supplier_settlement_figures(conn, settlement):
    if settlement["status"] == "draft":
        return _supplier_settlement_live_figures(conn, settlement)
    if not settlement["figures_json"]:
        raise RuntimeError(
            f"Settlement {settlement['settlement_code']} has no saved figures."
        )
    return json.loads(settlement["figures_json"])


def get_supplier_settlements():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT s.*, p.order_code, p.supplier, p.order_date,
                   p.invoice_number, p.location_id
            FROM supplier_settlements s
            JOIN purchase_orders p ON p.id = s.purchase_order_id
            ORDER BY s.id DESC
            """
        ).fetchall()
        settlements = []
        for row in rows:
            settlement = dict(row)
            settlement["figures"] = _supplier_settlement_figures(
                conn, settlement
            )
            settlements.append(settlement)
        return settlements
    finally:
        conn.close()


def get_supplier_settlement_candidates():
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT p.*,
                   COUNT(i.id) AS line_count,
                   COALESCE(SUM(i.received_quantity * i.unit_cost), 0) AS bill
            FROM purchase_orders p
            JOIN purchase_order_items i ON i.purchase_order_id = p.id
            WHERE p.status = 'received'
              AND p.checked_at IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM supplier_settlements s
                  WHERE s.purchase_order_id = p.id
              )
            GROUP BY p.id
            ORDER BY p.id DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_supplier_settlement(settlement_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT s.*, p.order_code, p.supplier, p.invoice_number,
                   p.order_date, p.status AS purchase_status,
                   p.checked_by, p.checked_at, p.location_id
            FROM supplier_settlements s
            JOIN purchase_orders p ON p.id = s.purchase_order_id
            WHERE s.id = ?
            """,
            (settlement_id,),
        ).fetchone()
        if row is None:
            return None

        settlement = dict(row)
        figures = _supplier_settlement_figures(conn, settlement)
        items = conn.execute(
            """
            SELECT i.*, p.actual_base
            FROM purchase_order_items i
            LEFT JOIN products p ON p.id = i.product_pk
            WHERE i.purchase_order_id = ?
            ORDER BY i.product_id
            """,
            (settlement["purchase_order_id"],),
        ).fetchall()
        settlement["figures"] = figures
        settlement["items"] = [dict(item) for item in items]
        settlement["supplier_returns"] = figures["returns"]
        settlement["payments"] = [
            dict(payment)
            for payment in conn.execute(
                """
                SELECT id, payment_date, amount_ks, method, reference, note,
                       foreign_amount, currency, fx_rate, paid_by, created_at,
                       source_prepayment_id
                FROM supplier_settlement_payments
                WHERE settlement_id = ?
                ORDER BY payment_date, id
                """,
                (settlement_id,),
            ).fetchall()
        ]
        settlement["adjustments"] = [
            dict(adjustment)
            for adjustment in conn.execute(
                """
                SELECT id, adjustment_date, amount, reason, created_by, created_at
                FROM supplier_settlement_adjustments
                WHERE settlement_id = ?
                ORDER BY adjustment_date, id
                """,
                (settlement_id,),
            ).fetchall()
        ]
        settlement["paid_total"] = sum(
            float(payment["amount_ks"] or 0)
            for payment in settlement["payments"]
        )
        payable = float(
            settlement["final_amount"]
            if settlement["final_amount"] is not None
            else figures["payable"]
        )
        settlement["balance_due"] = (
            0.0
            if settlement["status"] == "paid"
            else max(0.0, payable - settlement["paid_total"])
        )
        return settlement
    finally:
        conn.close()


def get_supplier_settlement_for_purchase(purchase_order_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id FROM supplier_settlements WHERE purchase_order_id = ?",
            (purchase_order_id,),
        ).fetchone()
        return row["id"] if row else None
    finally:
        conn.close()


def get_supplier_settlement_location_id(settlement_id):
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT p.location_id
            FROM supplier_settlements s
            JOIN purchase_orders p ON p.id = s.purchase_order_id
            WHERE s.id = ?
            """,
            (settlement_id,),
        ).fetchone()
        return row["location_id"] if row else None
    finally:
        conn.close()


def create_supplier_settlement(purchase_order_id, *, actor=""):
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Settlement preparer name is too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        purchase = conn.execute(
            """
            SELECT id, status, checked_at
            FROM purchase_orders
            WHERE id = ?
            """,
            (purchase_order_id,),
        ).fetchone()
        if purchase is None:
            raise ValueError("Purchase order not found.")
        if purchase["status"] != "received" or not purchase["checked_at"]:
            raise ValueError(
                "Only fully received and finance-checked purchase orders can be settled."
            )

        existing = conn.execute(
            "SELECT id FROM supplier_settlements WHERE purchase_order_id = ?",
            (purchase_order_id,),
        ).fetchone()
        if existing:
            _transfer_purchase_order_prepayments(
                conn, purchase_order_id, existing["id"]
            )
            _transfer_purchase_request_finance(
                conn, purchase_order_id, existing["id"]
            )
            conn.commit()
            return existing["id"]

        cursor = conn.execute(
            """
            INSERT INTO supplier_settlements
                (settlement_code, purchase_order_id, prepared_by)
            VALUES ('', ?, ?)
            """,
            (purchase_order_id, actor),
        )
        settlement_id = cursor.lastrowid
        settlement_code = f"STL-{settlement_id:05d}"
        conn.execute(
            "UPDATE supplier_settlements SET settlement_code = ? WHERE id = ?",
            (settlement_code, settlement_id),
        )
        _transfer_purchase_order_prepayments(
            conn, purchase_order_id, settlement_id
        )
        _transfer_purchase_request_finance(
            conn, purchase_order_id, settlement_id
        )
        conn.commit()
        return settlement_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_supplier_return(
    settlement_id,
    product_pk,
    quantity,
    reason,
    *,
    cost=None,
    actor="",
):
    quantity = _validated_stock_number(
        quantity, field_name="Supplier return quantity", allow_zero=False
    )
    reason = str(reason or "").strip()
    actor = str(actor or "").strip()
    if not reason:
        raise ValueError("A supplier return reason is required.")
    if len(reason) > 500 or len(actor) > 120:
        raise ValueError("Supplier return details are too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        settlement = conn.execute(
            """
            SELECT s.id, s.purchase_order_id, s.status, p.location_id
            FROM supplier_settlements s
            JOIN purchase_orders p ON p.id = s.purchase_order_id
            WHERE s.id = ?
            """,
            (settlement_id,),
        ).fetchone()
        if settlement is None:
            raise ValueError("Supplier settlement not found.")
        if settlement["status"] != "draft":
            raise ValueError("Supplier returns can only be edited while the settlement is a draft.")

        item = conn.execute(
            """
            SELECT i.*, p.id AS current_product_pk, p.generation AS current_generation,
                   p.product_id AS current_product_id,
                   p.product_name AS current_product_name,
                   p.unit AS current_unit, p.actual_base
            FROM purchase_order_items i
            JOIN products p ON p.id = i.product_pk
            WHERE i.purchase_order_id = ? AND i.product_pk = ?
            """,
            (settlement["purchase_order_id"], product_pk),
        ).fetchone()
        if item is None or item["generation"] != item["current_generation"]:
            raise ValueError("Product is not an active line on this purchase order.")

        previously_returned = conn.execute(
            """
            SELECT COALESCE(SUM(quantity), 0) AS quantity
            FROM supplier_returns
            WHERE purchase_order_id = ? AND product_pk = ?
            """,
            (settlement["purchase_order_id"], product_pk),
        ).fetchone()["quantity"]
        remaining = float(item["received_quantity"] or 0) - float(
            previously_returned or 0
        )
        if quantity > remaining + 1e-9:
            raise ValueError(
                f"Supplier return quantity cannot exceed the remaining received quantity ({remaining:g})."
            )
        relation = conn.execute(
            "SELECT pool_id FROM products WHERE id = ?", (product_pk,)
        ).fetchone()
        base_product_pk = relation["pool_id"] or product_pk
        expiry_allocations = _expiry_batch_allocations(
            conn,
            base_product_pk,
            settlement["location_id"],
            quantity * _stock_unit_factor(conn, product_pk),
            purchase_order_id=settlement["purchase_order_id"],
        )

        if cost is None or str(cost).strip() == "":
            cost = item["actual_base"]
        cost = _validated_stock_number(
            cost, field_name="Supplier return unit cost", allow_zero=False
        )
        cursor = conn.execute(
            """
            INSERT INTO supplier_returns
                (return_code, settlement_id, purchase_order_id, product_pk,
                 product_generation, product_id, product_name, unit,
                 location_id, quantity, cost, reason, created_by,
                 expiry_allocations_json)
            VALUES ('', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                settlement_id,
                settlement["purchase_order_id"],
                product_pk,
                item["generation"],
                item["product_id"],
                item["product_name"],
                item["unit"] or "",
                settlement["location_id"],
                quantity,
                cost,
                reason,
                actor,
                json.dumps(expiry_allocations),
            ),
        )
        return_id = cursor.lastrowid
        return_code = f"SRT-{return_id:05d}"
        conn.execute(
            "UPDATE supplier_returns SET return_code = ? WHERE id = ?",
            (return_code, return_id),
        )
        product = conn.execute(
            """
            SELECT id, product_id, product_name, unit, generation
            FROM products WHERE id = ?
            """,
            (product_pk,),
        ).fetchone()
        _record_stock_movement(
            conn,
            product,
            -quantity,
            "supplier_return",
            return_code,
            reason,
            actor,
            location_id=settlement["location_id"],
            batch_purchase_order_id=settlement["purchase_order_id"],
        )
        conn.commit()
        return return_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_supplier_return(settlement_id, return_id, *, actor=""):
    actor = str(actor or "").strip()
    if len(actor) > 120:
        raise ValueError("Supplier return editor name is too long.")
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        settlement = conn.execute(
            "SELECT status FROM supplier_settlements WHERE id = ?",
            (settlement_id,),
        ).fetchone()
        if settlement is None:
            raise ValueError("Supplier settlement not found.")
        if settlement["status"] != "draft":
            raise ValueError("Supplier returns can only be edited while the settlement is a draft.")
        returned = conn.execute(
            """
            SELECT * FROM supplier_returns
            WHERE id = ? AND settlement_id = ?
            """,
            (return_id, settlement_id),
        ).fetchone()
        if returned is None:
            raise ValueError("Supplier return not found.")
        if returned["source_request_return_id"] is not None:
            raise ValueError(
                "This request-level return is part of the direct purchase history."
            )
        product = conn.execute(
            """
            SELECT id, product_id, product_name, unit, generation
            FROM products WHERE id = ?
            """,
            (returned["product_pk"],),
        ).fetchone()
        if product is None or product["generation"] != returned["product_generation"]:
            raise ValueError("The returned product no longer exists in this generation.")
        _record_stock_movement(
            conn,
            product,
            float(returned["quantity"]),
            "supplier_return_cancel",
            returned["return_code"],
            "Supplier return cancelled",
            actor,
            location_id=returned["location_id"],
        )
        _restore_expiry_batches(
            conn,
            returned["expiry_allocations_json"],
            returned["location_id"],
        )
        conn.execute("DELETE FROM supplier_returns WHERE id = ?", (return_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_supplier_settlement_adjustment(
    settlement_id,
    adjustment,
    note="",
    *,
    adjustment_date=None,
    actor="",
    submission_token=None,
):
    if isinstance(adjustment, bool):
        raise ValueError("Settlement adjustment must be a valid number.")
    try:
        adjustment = float(str(adjustment or "0").replace(",", "").strip())
    except (TypeError, ValueError):
        raise ValueError("Settlement adjustment must be a valid number.") from None
    if not math.isfinite(adjustment):
        raise ValueError("Settlement adjustment must be a valid number.")
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    adjustment_date = str(adjustment_date or date.today().isoformat()).strip()
    try:
        if date.fromisoformat(adjustment_date).isoformat() != adjustment_date:
            raise ValueError
    except ValueError:
        raise ValueError("Choose a valid adjustment date.") from None
    if len(note) > 500:
        raise ValueError("Settlement adjustment note is too long.")
    if len(actor) > 120:
        raise ValueError("Settlement adjustment editor name is too long.")
    token = str(submission_token or uuid.uuid4().hex).strip()
    if not token or len(token) > 80:
        raise ValueError("Invalid adjustment form token.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        settlement = conn.execute(
            "SELECT status, adjust FROM supplier_settlements WHERE id = ?",
            (settlement_id,),
        ).fetchone()
        if settlement is None:
            raise ValueError("Supplier settlement not found.")
        if settlement["status"] != "draft":
            raise ValueError("Only draft supplier settlements can be adjusted.")
        conn.execute(
            """
            INSERT INTO supplier_settlement_adjustments
                (settlement_id, adjustment_date, amount, reason, created_by,
                 submission_token)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                settlement_id,
                adjustment_date,
                adjustment,
                note or "Adjustment",
                actor,
                token,
            ),
        )
        conn.execute(
            """
            UPDATE supplier_settlements
            SET adjust = COALESCE(adjust, 0) + ?, adjust_note = ?
            WHERE id = ?
            """,
            (adjustment, note, settlement_id),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "submission_token" in str(exc):
            raise ValueError("This adjustment form was already submitted.") from None
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def send_supplier_settlement(settlement_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        settlement = conn.execute(
            "SELECT * FROM supplier_settlements WHERE id = ?",
            (settlement_id,),
        ).fetchone()
        if settlement is None:
            raise ValueError("Supplier settlement not found.")
        if settlement["status"] != "draft":
            raise ValueError("Only draft supplier settlements can be sent.")
        purchase = conn.execute(
            "SELECT status, checked_at FROM purchase_orders WHERE id = ?",
            (settlement["purchase_order_id"],),
        ).fetchone()
        if (
            purchase is None
            or purchase["status"] != "received"
            or not purchase["checked_at"]
        ):
            raise ValueError(
                "The purchase order must be fully received and finance-checked before settlement."
            )
        figures = _supplier_settlement_live_figures(conn, settlement)
        if figures["missing"]:
            raise ValueError(
                "Actual Base is missing for: " + ", ".join(figures["missing"])
            )
        payable = figures["payable"]
        if not math.isfinite(payable) or payable < 0:
            raise ValueError("Settlement payable cannot be less than zero.")
        figures["adjustment_note"] = settlement["adjust_note"]
        figures["payable"] = payable
        conn.execute(
            """
            UPDATE supplier_settlements
            SET status = 'sent', final_amount = ?, figures_json = ?,
                sent_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (payable, json.dumps(figures), settlement_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def confirm_supplier_settlement(settlement_id):
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            UPDATE supplier_settlements
            SET status = 'confirmed', confirmed_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'sent'
            """,
            (settlement_id,),
        )
        if cursor.rowcount == 0:
            exists = conn.execute(
                "SELECT id FROM supplier_settlements WHERE id = ?",
                (settlement_id,),
            ).fetchone()
            if exists is None:
                raise ValueError("Supplier settlement not found.")
            raise ValueError("Only sent supplier settlements can be confirmed.")
        prepaid_total = conn.execute(
            """
            SELECT COALESCE(SUM(amount_ks), 0) AS total
            FROM supplier_settlement_payments WHERE settlement_id = ?
            """,
            (settlement_id,),
        ).fetchone()["total"]
        settlement = conn.execute(
            "SELECT final_amount FROM supplier_settlements WHERE id = ?",
            (settlement_id,),
        ).fetchone()
        if (
            prepaid_total > 0
            and prepaid_total >= float(settlement["final_amount"] or 0) - 1e-9
        ):
            last_payment = conn.execute(
                """
                SELECT payment_date, method, reference, paid_by
                FROM supplier_settlement_payments
                WHERE settlement_id = ?
                ORDER BY payment_date DESC, id DESC LIMIT 1
                """,
                (settlement_id,),
            ).fetchone()
            conn.execute(
                """
                UPDATE supplier_settlements
                SET status = 'paid', paid_at = ?, pay_method = ?,
                    pay_ref = ?, paid_by = ?
                WHERE id = ?
                """,
                (
                    last_payment["payment_date"],
                    last_payment["method"],
                    last_payment["reference"],
                    last_payment["paid_by"],
                    settlement_id,
                ),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def pay_supplier_settlement(
    settlement_id,
    paid_at,
    pay_method,
    pay_ref="",
    *,
    amount=None,
    foreign_amount=None,
    currency="",
    fx_rate=None,
    note="",
    submission_token=None,
    actor="",
):
    paid_at = str(paid_at or "").strip()
    try:
        if date.fromisoformat(paid_at).isoformat() != paid_at:
            raise ValueError
    except ValueError:
        raise ValueError("Choose a valid payment date.") from None
    pay_method = str(pay_method or "").strip()
    if pay_method not in {"cash", "bank_transfer", "other"}:
        raise ValueError("Choose a valid supplier payment method.")
    pay_ref = str(pay_ref or "").strip()
    note = str(note or "").strip()
    actor = str(actor or "").strip()
    currency = str(currency or "").strip().upper()
    if len(pay_ref) > 120 or len(note) > 500 or len(actor) > 120:
        raise ValueError("Supplier payment details are too long.")
    foreign_amount_value = None
    if str(foreign_amount or "").strip():
        foreign_amount_value = _validated_stock_number(
            foreign_amount, field_name="Foreign payment amount", allow_zero=False
        )
    fx_rate_value = None
    if str(fx_rate or "").strip():
        fx_rate_value = _validated_stock_number(
            fx_rate, field_name="Exchange rate", allow_zero=False
        )
    if (
        (foreign_amount_value is not None or fx_rate_value is not None or currency)
        and (
            foreign_amount_value is None
            or fx_rate_value is None
            or not currency
            or len(currency) > 10
        )
    ):
        raise ValueError(
            "Enter a currency, foreign amount, and exchange rate together."
        )
    token = str(submission_token or uuid.uuid4().hex).strip()
    if not token or len(token) > 80:
        raise ValueError("Invalid payment form token.")

    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        settlement = conn.execute(
            """
            SELECT * FROM supplier_settlements WHERE id = ?
            """,
            (settlement_id,),
        ).fetchone()
        if settlement is None:
            raise ValueError("Supplier settlement not found.")
        if settlement["status"] != "confirmed":
            if settlement["status"] == "paid":
                raise ValueError("This supplier settlement is already paid.")
            raise ValueError("Only confirmed supplier settlements can be paid.")
        if settlement["final_amount"] is None:
            raise ValueError("Confirm the settlement amount before recording payment.")
        payable = float(settlement["final_amount"])
        paid_total = float(
            conn.execute(
                """
                SELECT COALESCE(SUM(amount_ks), 0) AS total
                FROM supplier_settlement_payments WHERE settlement_id = ?
                """,
                (settlement_id,),
            ).fetchone()["total"]
            or 0
        )
        balance_due = max(0.0, payable - paid_total)
        if amount is None:
            payment_amount = balance_due
        else:
            payment_amount = _validated_stock_number(
                amount, field_name="Payment amount", allow_zero=True
            )
            if payment_amount <= 1e-9 and balance_due > 1e-9:
                raise ValueError("Payment amount must be greater than zero.")
        if payment_amount > balance_due + 1e-9:
            raise ValueError("Payment amount cannot exceed the remaining balance.")

        if payment_amount > 1e-9:
            conn.execute(
                """
                INSERT INTO supplier_settlement_payments
                    (settlement_id, payment_date, amount_ks, method, reference,
                     note, foreign_amount, currency, fx_rate, paid_by,
                     submission_token)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    settlement_id,
                    paid_at,
                    payment_amount,
                    pay_method,
                    pay_ref,
                    note,
                    foreign_amount_value,
                    currency,
                    fx_rate_value,
                    actor,
                    token,
                ),
            )
        new_paid_total = paid_total + payment_amount
        fully_paid = new_paid_total >= payable - 1e-9
        if fully_paid:
            conn.execute(
                """
                UPDATE supplier_settlements
                SET status = 'paid', paid_at = ?, pay_method = ?,
                    pay_ref = ?, paid_by = ?
                WHERE id = ? AND status = 'confirmed'
                """,
                (paid_at, pay_method, pay_ref, actor, settlement_id),
            )
        conn.commit()
        return {
            "paid": fully_paid,
            "paid_total": new_paid_total,
            "balance_due": max(0.0, payable - new_paid_total),
        }
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "submission_token" in str(exc):
            raise ValueError("This payment form was already submitted.") from None
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
